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
MONTHS = r'(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)'
SOURCE = r'(?:Statz|Pred\.gg|omeda\.city|no source|any source|every source|the (?:current )?sources?|a source)'
VERB = r'(?:lists|labels|publishes|shows|has|have|do not list|does not list|exists|exist|is still|are still|still (?:labels|lists|shows|publishes|has))'
CLAIM = re.compile(SOURCE + r'\b[^.;]{0,80}?\b' + VERB + r'\b|\bno [^.;]{0,40}sample exists\b|\b(?:not yet|yet)\b', re.I)
DATED = re.compile(r'\b\d{1,2} ' + MONTHS + r'[a-z]* 20\d\d\b|\b(?:since|on|in|from) (?:the )?\d{1,2} ' + MONTHS + r'\b|\b20\d\d-\d\d-\d\d\b', re.I)
PROSE = {'reason', 'limitation', 'limitations', 'alternative', 'rune_note', 'scope', 'error'}


def strings(value, path=''):
    if isinstance(value, dict):
        for k, v in value.items():
            yield from strings(v, path + '.' + k)
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from strings(v, '%s[%d]' % (path, i))
    elif isinstance(value, str):
        yield path, value


def undated_claims(document):
    for path, text in strings(document):
        key = re.sub(r'\[\d+\]$', '', path).rsplit('.', 1)[-1]
        if key not in PROSE or '.recheck_log' in path:  # recheck_log entries are dated run records.
            continue
        for sentence in re.split(r'(?<=[.;])\s+', text):
            if CLAIM.search(sentence) and not DATED.search(sentence):
                yield path, sentence


class ReviewProseTests(unittest.TestCase):
    def test_source_state_claims_carry_their_date(self):
        for name in ('reviewed_guidance.json', 'patch-1.17.json', 'official-additions.json'):
            found = list(undated_claims(json.loads((ROOT / name).read_text(encoding='utf-8'))))
            with self.subTest(file=name):
                self.assertEqual(found, [], 'date these source-state claims ("On 21 Dec 2026 Statz listed ...")')

    def test_guard_catches_the_sentences_that_went_stale(self):
        for text in ('Statz still labels its sample 1.18, so no part was chosen on win rate.',
                     'The new Bulk and Thick Hide blessings are not yet listed by any source this app reads.',
                     'No Statz or Pred.gg role sample exists for this role.',
                     'Statz lists offlane Valmont only on Master+ and Paragon (under 40 games).',
                     'Official kit only; Statz and Pred.gg do not list Faith yet.'):
            with self.subTest(text=text):
                self.assertTrue(list(undated_claims({'limitation': text})))
        for text in ('On 21 Dec 2026 Statz listed offlane Valmont only on Master+ and Paragon.',
                     'When this pass was written (21 Dec 2026) no source this app read published 1.19 kit or item text.',
                     'Statz labelled its sample 1.18 then, so no part was chosen on win rate.'):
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


if __name__ == '__main__':
    unittest.main()
