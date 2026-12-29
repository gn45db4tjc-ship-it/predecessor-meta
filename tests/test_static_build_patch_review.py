import copy,json,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import predecessor_meta as m

class BuildPatchReviewTests(unittest.TestCase):
    def setUp(self):
        self.packet=json.loads((Path(m.__file__).parent/'reviewed_guidance.json').read_text(encoding='utf8'))
    def test_build_only_review_does_not_advance_full_strategy_dates(self):
        m.validate_guidance_packet(self.packet,None)
        # The strategy dates move only with an actual strategy review (the 8 Nov 1.18 review), not a build-only pass.
        # The 1.19 build pass (21 Dec 2026) keeps its own date.
        self.assertEqual(self.packet['patch'],'1.18')
        self.assertTrue(self.packet['reviewed_at'].startswith('2026-11-08'))
        self.assertEqual(self.packet['guidance']['maintenance_review']['kind'],'1.18 strategy review')
        self.assertTrue(self.packet['guidance']['build_patch_review']['reviewed_at'].startswith('2026-12-21'))
        self.assertNotEqual(self.packet['reviewed_at'],self.packet['guidance']['build_patch_review']['reviewed_at'])
        review=self.packet['guidance']['build_patch_review']
        # Four experimental plans were retired in the 1.18 pass on the owner's 28 Oct decision (docs/PATCH-DAY-1.18.md);
        # the 1.18 strategy review added Kaelen's first plan (8 Nov); the 21 Dec low-data review added Faith Support,
        # Kaelen Support, Kaelen Offlane and Zinx Midlane; 27 Dec added Faith Carry.
        self.assertEqual(sum(review['summary'].values()),114)
        self.assertEqual(review['patch'],'1.19')
        # The pass is bound to the live 1.19 and 1.18.2 articles and the published 1.19.1 hotfix (release date unverified);
        # the 1.18 article is no longer listed.
        self.assertEqual(set(review['article_fingerprints']),{'1.19','1.18.2','1.19.1'})
        # The owner's 28 Oct 2026 parking of Akeron Support and Wukong Offlane was superseded by the 21 Dec standing
        # instruction (reviewed builds for every hero, especially low-data ones): both are resolved and stay experimental.
        self.assertEqual(review['summary']['unresolved'],0)
        rows={(r['slug'],r['role']):r for r in self.packet['guidance']['builds']}
        for key in (('akeron','support'),('wukong','offlane')):
            self.assertEqual(rows[key]['patch_review']['result'],'checked and retained');self.assertTrue(rows[key]['experimental_role'])
        self.assertNotIn('next_weekly_review',self.packet['guidance']['maintenance_review'])
    def test_missing_fingerprints_or_mechanics_cannot_be_approved(self):
        for mutate in (lambda p:p['guidance']['build_patch_review']['article_fingerprints'].clear(),lambda p:p['guidance']['builds'][0].pop('source_preconditions')):
            p=copy.deepcopy(self.packet);mutate(p)
            with self.assertRaises(ValueError):m.validate_guidance_packet(p,None)
    def test_missing_reason_or_alternative_is_not_a_review(self):
        for field in ['reason','alternative','limitation']:
            p=copy.deepcopy(self.packet);p['guidance']['builds'][0]['patch_review'][field]=''
            with self.assertRaises(ValueError):m.validate_guidance_packet(p,None)
    def test_definition_fallback_needs_exact_dated_source_and_matches_plan_precondition(self):
        p=copy.deepcopy(self.packet);first=next(iter(p['guidance']['build_patch_review']['loadout_definitions'].values()));first['sources'][0]['sha256']='invalid'
        with self.assertRaises(ValueError):m.validate_guidance_packet(p,None)
        p=copy.deepcopy(self.packet);del p['guidance']['build_patch_review']['loadout_definitions'][p['guidance']['builds'][0]['augment']]
        with self.assertRaises(ValueError):m.validate_guidance_packet(p,None)
    def test_editorial_replay_does_not_depend_on_optional_pred_or_mutate_sources(self):
        b={'official':{'live':{'version':'1.19'}},'tool_version':'older','generated_at':'2026-09-21T00:00:00Z','patch':'1.16','sources':{'statz_hero_pages':{'fetched_at':'2026-09-21T00:00:00Z'}},'heroes':{},'tier_list':[{'matches':123,'winRate':51}],'pred_game_data':{'status':'failed','heroes':{}},'guidance':{'patch':'1.16.4','reviewed_at':'2026-09-14T00:00:00Z','status':'needs review'}}
        original=copy.deepcopy(b)
        # Validation of real bundle entities is exercised by the six-bundle receipt;
        # this fixture isolates the editorial-only publication path.
        with patch.object(m,'validate_guidance_packet'),patch.object(m,'bundle_is_publishable',return_value=True):
            result=m.review_saved_sources(b)
        self.assertEqual(b,original)
        for key in ('sources','heroes','tier_list','patch','generated_at','pred_game_data'):self.assertEqual(result[key],b[key])
        self.assertEqual(result['guidance']['reviewed_at'],b['guidance']['reviewed_at'])
        self.assertEqual(result['guidance']['status'],'needs review')
        self.assertEqual(result['guidance']['build_patch_review']['patch'],'1.19')
        with patch.object(m,'validate_guidance_packet'),patch.object(m,'bundle_is_publishable',return_value=True):
            self.assertIs(m.review_saved_sources(result),result)
            result['guidance']['builds'][0]['why']='an obsolete published draft'
            self.assertNotEqual(m.review_saved_sources(result)['guidance']['builds'][0]['why'],'an obsolete published draft')
    def test_yin_melee_effect_and_serath_new_loadout_and_greystone_defense_are_recorded(self):
        rows={(r['slug'],r['role']):r for r in self.packet['guidance']['builds']}
        yin=rows['yin','jungle'];self.assertIn('does not grant Yin ranged extra projectiles',yin['why'])
        # 2.32 build review: Serath Jungle defaults to Weald (Thraex is the stated alternative); Greystone Offlane
        # keeps dedicated defense through Aegis Of Agawar in the core and Giant's Ring in the finish.
        self.assertEqual(rows['serath','jungle']['eternal'],'Weald')
        self.assertIn('Aegis Of Agawar',rows['greystone','offlane']['core']);self.assertIn("Giant's Ring",rows['greystone','offlane']['finish'])
        # 1.19 pass: every plan keeps its 1.18 review as the previous one, with the 1.18 parts and dates
        # (Kaelen's from the 8 Nov strategy review that gave him his first plan).
        new={('faith','support'),('kaelen','support'),('kaelen','offlane'),('zinx','midlane'),
             # After the PR 281 verification: every other hero and role a rank offers.
             ('morigesh','offlane'),('yin','carry'),('dekker','carry'),('murdock','offlane'),('eden','jungle'),('eden','midlane'),
             ('eden','offlane'),('howitzer','offlane'),('lt-belica','carry'),('maco','midlane'),('yurei','offlane'),
             # 24 Dec: pairs the first 1.19 collection newly offers.
             ('skylar','midlane'),('twinblast','midlane'),('grux','support'),('mourn','offlane'),('faith','midlane'),
             # 27 Dec: first offered in the 26 Dec collection.
             ('faith','carry')}
        for key,r in rows.items():
            if key in new:
                # 21 Dec low-data review: a new plan has no earlier review to keep.
                self.assertNotIn('previous_review',r);self.assertEqual(r['patch_review']['result'],'changed');self.assertEqual(r['patch'],'1.19');continue
            prev=r['previous_review']
            self.assertEqual(prev['patch'],'1.18');self.assertFalse(prev['active']);self.assertEqual(prev['status'],'historical review')
            self.assertTrue(prev['reviewed_at'].startswith('2026-11-08' if key==('kaelen','jungle') else '2026-11-07'))
            self.assertEqual(r['patch'],'1.19');self.assertEqual(r['patch_review']['reviewed_at'],r['reviewed_at'])
        # Krix lost Regenerative Tissue and Predator in 1.19; no plan selects a removed blessing.
        for r in rows.values():
            self.assertFalse({'Regenerative Tissue','Predator','Serration'}&set(r.get('blessings') or []),r['slug'])
    def test_unresolved_published_hotfix_article_cannot_be_left_out_of_the_pass(self):
        # 1.19.1's notes state no release date ('release date unverified'); the engine requires it among the reviewed articles.
        self.assertIn('1.19.1',self.packet['guidance']['build_patch_review']['article_fingerprints'])
    def test_supplement_plan_on_the_build_pass_patch_keeps_its_grade(self):
        # 21 Dec 2026: the Valmont supplement plan moved to the 1.19 build pass while his grade stays on the 1.18 packet.
        import patch_support
        data=patch_support.load();self.assertEqual(data['plans'][0]['patch'],self.packet['guidance']['build_patch_review']['patch'])
        self.assertIn(('valmont','midlane'),{(e['slug'],e['role']) for e in self.packet['guidance']['meta_review']['entries']})
        m.validate_guidance_packet(self.packet,None)
        moved=copy.deepcopy(data);moved['plans'][0]['patch']='1.17.2'
        with patch.object(patch_support,'load',return_value=moved),self.assertRaisesRegex(ValueError,'meta review'):m.validate_guidance_packet(self.packet,None)
if __name__=='__main__':unittest.main()
