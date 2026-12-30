"""A release date written without a year (Codex audit #239 F6, PRED-M11).

The 1.18 article says "Update 1.18: Frostbite launches on Tuesday 3rd November" with no year. The parser used the
clock's year, so from 1 Jan 2027 the live article read as a 2027 announcement and every collection would refuse
1.18. The year now comes from the article's own publication date ("Nov 3, 2026"), a written weekday must match,
and a date that cannot be placed within half a year of its anchor is withheld rather than guessed.
"""
import datetime as dt
import unittest
from pathlib import Path
from unittest.mock import patch

import predecessor_meta as m

FIXTURE = Path(__file__).resolve().parent / 'fixtures' / 'patch_importer' / 'PatchNotes_1.18.html'
URL = 'https://www.predecessorgame.com/en-US/news/patch-notes/Patch_Notes_1.18'


def at(*ymd):
    return dt.datetime(*ymd, 12, tzinfo=dt.timezone.utc)


def parse(html, now):
    with patch.object(m, 'now_utc', return_value=now):
        return m.official_parse(html, URL)


def article(sentence, published='Nov 3, 2026', hotfix=None):
    label = '<span>%s</span>' % published if published else ''
    fix = '<h2>Hotfix v1.18.1</h2><p>%s</p>' % hotfix if hotfix else ''
    return ('<html><body><h1>Update 1.18: Frostbite Patch Notes</h1>' + label +
            '<div class="cms-news-rich-text"><p>%s</p>%s</div></body></html>' % (sentence, fix))


class ArchivedArticle(unittest.TestCase):
    def test_the_archived_1_18_article_stays_live_on_3_november_2026_across_new_year(self):
        html = FIXTURE.read_text(encoding='utf8')
        for now in (at(2026, 11, 26), at(2026, 12, 31), at(2027, 1, 1), at(2027, 4, 1)):
            a = parse(html, now)
            self.assertEqual((a['version'], a['status'], a['release_date']), ('1.18', 'live', '2026-11-03'), now)

    def test_before_its_launch_day_the_archived_article_is_announced(self):
        a = parse(FIXTURE.read_text(encoding='utf8'), at(2026, 11, 2))
        self.assertEqual((a['status'], a['release_date']), ('announced', '2026-11-03'))


class YearResolution(unittest.TestCase):
    def test_a_written_year_is_used_as_written(self):
        a = parse(article('Update 1.18 launches on 3rd November 2026.', published=None), at(2027, 1, 1))
        self.assertEqual((a['status'], a['release_date']), ('live', '2026-11-03'))

    def test_the_day_of_the_month_may_be_written_with_of(self):
        # Codex verify of PR #241 (VERIFY-7 a): "the 3rd of December" was read as no date.
        for text, published, expected in (('Tuesday the 3rd of December', 'Dec 1, 2024', '2024-12-03'),
                                          ('Thursday the 3rd of December 2026', 'Dec 1, 2026', '2026-12-03'),
                                          ('3 of December, 2026', 'Dec 1, 2026', '2026-12-03'),
                                          ('Friday the 3rd of December 2026', 'Dec 1, 2026', None)):
            with self.subTest(text):
                self.assertEqual(parse(article('It launches on %s.' % text, published=published), at(2026, 12, 20))['release_date'], expected)
        for text in ('24th of November 2026',):
            fixed = parse(article('It launches on 3rd November.', hotfix=text), at(2026, 12, 20))
            self.assertEqual(fixed['hotfixes'][0]['release_date'], '2026-11-24')

    def test_a_december_article_announcing_january_takes_the_next_year(self):
        a = parse(article('Update 1.19 launches on 5th January.', published='Dec 20, 2026'), at(2026, 12, 21))
        self.assertEqual((a['status'], a['release_date']), ('announced', '2027-01-05'))

    def test_a_written_weekday_must_match_the_year(self):
        # 3 November is a Tuesday in 2026 and a Wednesday in 2027.
        self.assertEqual(parse(article('It launches on Tuesday 3rd November.'), at(2027, 1, 1))['release_date'], '2026-11-03')
        wrong = parse(article('It launches on Friday 3rd November.'), at(2027, 1, 1))
        self.assertEqual((wrong['status'], wrong['release_date']), ('release date unverified', None))

    def test_a_written_weekday_must_match_a_written_year(self):
        # Muse review of PR #241: with the year written, the weekday was not checked at all.
        good = parse(article('It launches on Tuesday 3rd November 2026.', published=None), at(2027, 1, 1))
        self.assertEqual(good['release_date'], '2026-11-03')
        wrong = parse(article('It launches on Friday 3rd November 2026.', published=None), at(2027, 1, 1))
        self.assertEqual((wrong['status'], wrong['release_date']), ('release date unverified', None))
        self.assertIsNone(m.release_year('3', 'November', '2026', dt.date(2026, 11, 3), 'Friday'))
        # The month-first fallback must not then read "November 2026" as 20 November.
        self.assertEqual(parse(article('It launches in November 2026.', published=None), at(2027, 1, 1))['release_date'], None)
        self.assertEqual(parse(article('It launches on November 20, 2026.', published=None), at(2027, 1, 1))['release_date'], '2026-11-20')

    def test_a_short_weekday_is_checked_like_a_full_one(self):
        # Poller verify of PR #241 at 8678a76: 3 November 2026 is a Tuesday.
        for day, expected in (('Tue', '2026-11-03'), ('Tues.', '2026-11-03'), ('Tue,', '2026-11-03'), ('Fri', None), ('Mon.', None), ('Thurs,', None)):
            for sentence in ('It launches on %s 3rd November 2026.', 'It launches on %s the 3rd of November.', 'It launches on %s November 3rd, 2026.'):
                with self.subTest(day=day, sentence=sentence):
                    self.assertEqual(parse(article(sentence % day), at(2027, 1, 1))['release_date'], expected)
        self.assertEqual(parse(article('It launches with the Sun skin on 3rd November 2026.'), at(2027, 1, 1))['release_date'], '2026-11-03')

    def test_a_weekday_or_year_written_in_another_form_is_still_checked(self):
        # Codex verify of PR #241 (VERIFY-4 a): "Friday the 3rd" skipped the weekday check, and "3rd November, 2027"
        # dropped the year after the comma and took the article's 2026. Both read as live on 3 November 2026.
        for sentence in ('It launches on Friday the 3rd November 2026.', 'It launches on Friday, the 3rd November.',
                         'It launches on Tuesday 3rd November, 2027.', 'It launches on Friday, November 3rd, 2026.'):
            a = parse(article(sentence), at(2027, 1, 1))
            self.assertEqual((a['status'], a['release_date']), ('release date unverified', None), sentence)
        self.assertEqual(parse(article('It launches on Tuesday the 3rd November 2026.'), at(2027, 1, 1))['release_date'], '2026-11-03')
        self.assertEqual(parse(article('It launches on Wednesday 3rd November, 2027.'), at(2027, 1, 1))['release_date'], '2027-11-03')
        a = parse(article('Update 1.18 launches on 3rd November.', hotfix='5th January, 2027'), at(2027, 1, 6))
        self.assertEqual(a['hotfixes'][0]['release_date'], '2027-01-05')
        html = article('Update 1.18 launches on 3rd November.').replace('</div>', '<p>v1.18.1 - 5th January, 2027</p></div>')
        self.assertEqual(parse(html, at(2027, 1, 6))['hotfixes'][0]['release_date'], '2027-01-05')

    def test_without_a_publication_date_the_clock_anchors_the_nearest_year(self):
        self.assertEqual(parse(article('Update 1.18 launches on 3rd November.', published=None), at(2027, 1, 1))['release_date'], '2026-11-03')

    def test_a_date_far_from_its_anchor_is_withheld(self):
        a = parse(article('Update 1.18 launches on 3rd May.', published='Nov 3, 2026'), at(2026, 11, 26))
        self.assertEqual((a['status'], a['release_date']), ('release date unverified', None))

    def test_a_hotfix_after_new_year_takes_the_year_after_the_article(self):
        a = parse(article('Update 1.18 launches on 3rd November.', hotfix='5th January'), at(2027, 1, 6))
        self.assertEqual(a['hotfixes'], [{'heading': 'Hotfix v1.18.1', 'version': '1.18.1', 'release_date': '2027-01-05', 'status': 'live'}])

    def test_the_helper_rejects_an_impossible_day(self):
        self.assertIsNone(m.release_year('31', 'February', None, dt.date(2026, 11, 3)))


if __name__ == '__main__':
    unittest.main()
