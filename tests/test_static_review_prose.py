"""Review prose must not make claims about a source's current state that a later collection can make false.

24 Dec 2026 (Codex VERIFY-4 and VERIFY-5 on PR 281): twice, limitation and reason text written in the present tense
("Statz labels its sample 1.18", "no source yet lists Bulk", "no role sample exists") became false when the 23 Dec
collection arrived. A sentence in review prose that says what a source lists, labels, publishes or lacks must carry the
date it was true, so it stays true as a record."""
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MONTHS = r'(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*'
DATE = r'\d{1,2} ' + MONTHS + r'(?: 20\d\d)?|20\d\d-\d\d-\d\d'
SOURCE = (r"(?:Statz|Pred\.gg|omeda\.city|(?:no|any|every|a|the) (?:current )?sources?|sources|neither Statz|nor Pred\.gg)"
          r"(?:'s)?(?: (?:data|game data|text|kit text|tooltip|sample|numbers|labels|page))?")
VERB = (r"(?:lists|labels|publishes|shows|includes|omits|(?:has|have)(?! (?:been|had|\w+ed)\b)|reports|carries|says|puts|gives|offers"
        r"|exists?|(?:has|have) been (?:down|unavailable|unreadable|failing)|(?:is|are) (?:unavailable|down|unreadable|on \d|labelled|from \d|thin|not available)|remains|now (?:lists|shows|labels|has|describes|states|publishes)"
        r"|still (?:labels|lists|shows|publishes|has|carries|contains)|also lists|only lists|no longer \w+|currently \w+|hasn't \w+|has not \w+"
        r"|do(?:es)?(?:n't| not)(?: currently| yet)? (?:list|show|publish|have|label|include)|cannot(?: currently)? be read|can(?:'t| not) be read)")
CLAIM = re.compile('|'.join((
    SOURCE + r"\b[^.;,]{0,80}?\b" + VERB + r"\b",
    r"\b(?:is|are)(?:n't| not)(?: yet)? listed\b|\bnot listed by\b|\bunlisted\b|\b(?:missing|absent) from (?:Statz|Pred\.gg|omeda)",
    r"\bno (?:statistical |collected |rank |role |Gold\+ |play |build )*(?:role )?(?:samples?|grade)\b(?!-)",
    r"\bno (?:Statz|Pred\.gg|omeda\.city)(?: Gold\+)? (?:data|page|sample|text|grade)\b|\bno statistical data\b",
    r"\bno [^.;]{0,40}(?:sample|grade) exists\b|\bno games are recorded\b",
    r"\bsample is (?:still )?(?:small|thin|labelled|under)\b|\bonly \d[\d,]* (?:Gold\+ )?games\b|\bunder 100 games\b|\bsample:? \d[\d,]* games\b|\bwin rate (?:is|of) \d",
    r"\bcurrent (?:Pred\.gg|Statz|omeda\.city|source)",
    r"\bnot yet (?:listed|published|labelled|available|read|lists?|shows?)\b|\bdo(?:es)? not yet\b",
    r"\b(?:list|lists|listed|publish|publishes|published|label|labels|show|shows|sample)\b[^.;]{0,40}\byet\b")), re.I)
# A claim is dated when a date comes before or inside it in its own clause, right after it in the same clause ("... on 21
# Dec 2026"), or when its sentence opens a dated era ("From the 1.18 review: ...", that sentence only). A regex cannot read
# meaning, so this guard catches the forms that went stale in this repository, not every possible undated claim.
BEFORE = re.compile(r'\b(?:' + DATE + r')\b', re.I)
CLAUSE = re.compile(r'(?:,|\b(?:and|but|while)) (?=(?:Statz|Pred\.gg|omeda\.city|no source|any source|the sources?|sources)\b)', re.I)
ERA = re.compile(r'^\W*From the \d+\.\d+(?:\.\d+)? (?:strategy |build )?review\b', re.I)
AFTER = re.compile(r'^[^,;.]{0,60}?(?:\b(?:on|in|as of|since|before|until|from) (?:the )?|\()(?:' + DATE + r')\b', re.I)
# Source text copied as published, and dated run records, are not review prose.
SOURCE_TEXT = {'source_preconditions', 'source_abilities', 'item_effects', 'ability_text', 'augment_description', 'description',
               'text', 'before', 'after', 'abilities', 'effects', 'base_stats', 'title', 'url', 'source', 'sources', 'image',
               'identity_source', 'recheck_log', 'stats', 'source_stats', 'evidence', 'name', 'display_name', 'change'}


def strings(value, path=()):
    if isinstance(value, dict):
        for k, v in value.items():
            if k not in SOURCE_TEXT:
                yield from strings(v, path + (k,))
    elif isinstance(value, list):
        for v in value:
            yield from strings(v, path)
    elif isinstance(value, str):
        yield '.'.join(path), value


def undated_claims(document):
    for path, text in strings(document):
        for sentence in re.split(r'(?<=[.;])\s+', text):
            era = ERA.search(sentence)
            for m in CLAIM.finditer(sentence):
                before = sentence[:m.end()]
                clause = before[max([0] + [c.end() for c in CLAUSE.finditer(before) if c.end() <= m.start()]):]
                if not era and not BEFORE.search(clause) and not AFTER.search(sentence[m.end():]):
                    yield path, sentence
                    break


class ReviewProseTests(unittest.TestCase):
    def test_source_state_claims_carry_their_date(self):
        # Every string except source text copied as published (Codex VERIFY-6: the first guard read six fields only).
        for name in ('reviewed_guidance.json', 'patch-1.17.json', 'official-additions.json'):
            found = list(undated_claims(json.loads((ROOT / name).read_text(encoding='utf-8'))))
            with self.subTest(file=name):
                self.assertEqual(found, [], 'date these source-state claims ("On 21 Dec 2026 Statz listed ...")')

    def test_guard_catches_the_sentences_that_went_stale(self):
        for text in ('Statz still labels its sample 1.18, so no part was chosen on win rate.',
                     'The new Bulk and Thick Hide blessings are not yet listed by any source this app reads.',
                     'No Statz or Pred.gg role sample exists for this role.',
                     'Statz lists offlane Valmont only on Master+ and Paragon (under 40 games).',
                     'Official kit only; Statz and Pred.gg do not list Faith yet.',
                     # Codex VERIFY-6 on afbc7ff: phrasings and fields the first guard missed.
                     "Faith isn't listed on Statz.", 'No statistical role sample.', "Pred.gg's game data cannot be read.",
                     "Statz doesn't list this role.", 'Statz still carries 1.18 text.', 'Statz reports 1.18.',
                     'Statz has no sample, unlike on 21 Dec 2026.', 'the current Pred.gg text says the healing can stack.',
                     # Codex VERIFY-7 on eb85103: an era label masked later sentences, and more phrasings.
                     'From the 1.18 review: plan holds. Statz lists no sample for this role.', 'Pred.gg is unavailable.',
                     "Statz hasn't listed this role.", 'Statz does not currently list this role.', 'Faith has no Pred.gg page.',
                     'No Pred.gg data for Faith.', 'Not listed by any source.', "Statz's sample is labelled 1.19.",
                     'The sample is under 100 games.', 'Only 40 games.',
                     'Patch 1.19 (2026-12-15) is live and Statz lists no sample.',
                     'Since 21 Dec 2026 the plan is manual, Statz lists no sample.', 'Pred.gg has been down.',
                     'Statz data for this role is thin.', 'Faith is missing from Statz.', 'Sample: 40 games.',
                     'Win rate is 52% on Gold+.', 'Pred.gg data is not available.'):
            with self.subTest(text=text):
                for field in ('limitation', 'why', 'caution', 'rank_note', 'role_evidence', 'pick_when', 'notes'):
                    self.assertTrue(list(undated_claims({field: text})), field)
        for text in ('On 21 Dec 2026 Statz listed offlane Valmont only on Master+ and Paragon.',
                     'When this pass was written (21 Dec 2026) no source this app read published 1.19 kit or item text.',
                     'Statz labelled its sample 1.18 then, so no part was chosen on win rate.',
                     'No Statz Gold+ sample for this role on 21 Dec 2026.', 'Zinx has no dash of her own.'):
            with self.subTest(text=text):
                self.assertEqual(list(undated_claims({'limitation': text})), [])

    def test_every_grade_records_its_reference_sample_label(self):
        # Muse review of 0a4f7ed: evidence.patch is optional in the validator, so the committed packet is checked here.
        meta = json.loads((ROOT / 'reviewed_guidance.json').read_text(encoding='utf-8'))['guidance']['meta_review']
        self.assertEqual(len(meta['entries']), 72)
        for e in meta['entries']:
            with self.subTest(grade=(e['slug'], e['role'])):
                self.assertEqual(e['evidence'].get('patch'), '1.19')
        # Interim review (owner's 21 Dec pick): the grades are judged for 1.19 (patch) while sample_patch names the strategy
        # packet's patch; since 24 Dec every grade cites Statz's Gold+ sample labelled 1.19.
        self.assertEqual((meta['patch'], meta['sample_patch']), ('1.19', '1.18'))

    def test_notes_describe_their_own_hero_and_items(self):
        # Antigravity review of 6193c4a: Dekker's notes copied from Zinx named Zinx's ultimate, Eden's change list named two
        # of Faith's abilities, and Faith's note called Lunaria the strongest item on magical power when it was the weakest.
        packet = json.loads((ROOT / 'reviewed_guidance.json').read_text(encoding='utf-8'))
        owners = {}
        for r in packet['change_review'] + packet['unverified_changes']:
            if r.get('kind') == 'hero':
                owners.setdefault(re.sub(r' \[.*', '', r.get('field') or ''), set()).add(r['key'])
        additions = json.loads((ROOT / 'official-additions.json').read_text(encoding='utf-8'))
        for entry in additions['additions']:
            for slug, hero in (entry.get('heroes') or {}).items():
                for a in hero.get('abilities') or []:
                    owners.setdefault(a.get('display_name') or a.get('name') or '', set()).add(slug)
        self.assertIn('faith', owners['Benediction'])
        self.assertIn('zinx', owners['Neural Regenesis'])
        # Two-word names only: one-word names ("Curse", "Siphon") are also ordinary words, items or another hero's ability.
        names = {n: s for n, s in owners.items() if ' ' in n}
        names['Benediction'] = owners['Benediction']
        found = []
        for p in packet['guidance']['builds']:
            own_changes = re.sub(r'\); .*', ')', (p.get('patch_review') or {}).get('reason') or '')
            texts = [p.get('title'), p.get('why'), p.get('caution'), own_changes] + [n['reason'] for n in p.get('item_notes') or []]
            found += [(p['slug'], p['role'], n) for n, s in names.items() if p['slug'] not in s for t in texts if t and n in t]
        self.assertEqual(found, [], 'a plan names another hero\'s ability')
        for p in packet['guidance']['builds']:
            power = {i: float(p['source_preconditions']['items'][i]['stats'].get('Magical power') or 0) for i in p['core'] if i in p['source_preconditions'].get('items', {})}
            for n in p.get('item_notes') or []:
                if n['reason'].startswith('The most magical power'):
                    with self.subTest(plan=(p['slug'], p['role']), item=n['item']):
                        self.assertEqual(power[n['item']], max(power.values()))


if __name__ == '__main__':
    unittest.main()
