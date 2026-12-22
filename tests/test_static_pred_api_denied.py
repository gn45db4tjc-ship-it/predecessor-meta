"""Pred.gg API denials (2.43.1). Rocket verified on 2 Oct 2026 that pred.gg/gql answers anonymous hero metadata but returns
hero.generalStatistic as null with a GraphQL "Forbidden" error under HTTP 200. Check GraphQL errors, not only the HTTP
status; stop on denied fields; keep the API path gated on Pred.gg's approval (OAuth grant, quotas and permission to
publish statistics are unconfirmed)."""
import json, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
import predecessor_meta as m
import pred_api

TOKEN = 'test-token-not-real'


def reply(body):
    return lambda payload, headers, **kw: (200, json.dumps(body).encode())


class GraphQLDenials(unittest.TestCase):
    def test_a_forbidden_field_among_other_errors_is_a_denial(self):
        body = {'errors': [{'message': 'Forbidden', 'path': ['hero', 'generalStatistic']}, {'message': 'Something else'}], 'data': {'hero': {'generalStatistic': None}}}
        with self.assertRaises(pred_api.PredApiUnauthorized):
            pred_api.graphql('query { hero { generalStatistic { matches } } }', post=reply(body), token=TOKEN)

    def test_a_null_statistic_without_an_error_is_a_denial_not_empty_data(self):
        body = {'data': {'currentBalanceStatistic': None, 'hero': {'slug': 'kira', 'generalStatistic': None}}}
        with self.assertRaises(pred_api.PredApiUnauthorized):
            pred_api.graphql('query { x }', post=reply(body), token=TOKEN)

    def test_metadata_without_statistics_still_works(self):
        body = {'data': {'heroes': [{'slug': 'kira', 'name': 'Kira'}]}}
        self.assertEqual(pred_api.graphql('query { heroes { slug } }', post=reply(body), token=TOKEN)['heroes'][0]['slug'], 'kira')


class ApprovalGate(unittest.TestCase):
    def test_credentials_alone_do_not_enable_the_api(self):
        self.assertFalse(m.pred_api_approved())   # free_hosting.json: Pred.gg has not approved yet
        self.assertIsNone(m.pred_source_fetch({'PRED_API_TOKEN': TOKEN}))

    def test_approval_and_credentials_enable_the_api(self):
        with patch.object(m, 'pred_api_approved', return_value=True), tempfile.TemporaryDirectory() as d, patch.object(m, 'DATA_DIR', Path(d)):
            self.assertIsNotNone(m.pred_source_fetch({'PRED_API_TOKEN': TOKEN}))


class DenialIsRemembered(unittest.TestCase):
    def test_a_denial_stops_the_api_for_these_credentials_until_they_change(self):
        forbidden = lambda payload, headers, **kw: (200, json.dumps({'errors': [{'message': 'Forbidden'}], 'data': None}).encode())
        with patch.object(m, 'pred_api_approved', return_value=True), tempfile.TemporaryDirectory() as d, patch.object(m, 'DATA_DIR', Path(d)), \
                patch.object(pred_api, '_post', forbidden), patch.object(m, 'http_get', return_value=('<html></html>', 200, 0.1)) as public:
            fetch = m.pred_source_fetch({'PRED_API_TOKEN': TOKEN})
            fetch('https://pred.gg/heroes')
            self.assertEqual(fetch.api_failed, ['PredApiUnauthorized'])
            self.assertEqual(public.call_count, 1)   # the run continued on the public pages
            self.assertTrue((Path(d) / 'pred-api-denied.json').exists())
            self.assertNotIn(TOKEN, (Path(d) / 'pred-api-denied.json').read_text(encoding='utf8'))   # never the credential itself
            # The next run does not ask the API again. Since PRED-M11 (audit #239 F8) it says so instead of looking
            # like a run without the API, so the bundle can record the API's health.
            again = m.pred_source_fetch({'PRED_API_TOKEN': TOKEN})
            self.assertEqual(again.api_failed, ['denied earlier for these credentials'])
            with patch.object(pred_api, '_post', side_effect=AssertionError('the API was asked again')):
                again('https://pred.gg/heroes')
            self.assertEqual(public.call_count, 2)
            self.assertIsNotNone(m.pred_source_fetch({'PRED_API_TOKEN': 'a-new-token'}))  # new credentials may try

    def test_refusing_a_second_set_keeps_the_first(self):
        # Codex verify of PR #241 (VERIFY-7 e): the file held only the last refusal, so A was asked again after B.
        forbidden = lambda payload, headers, **kw: (200, json.dumps({'errors': [{'message': 'Forbidden'}], 'data': None}).encode())
        with patch.object(m, 'pred_api_approved', return_value=True), tempfile.TemporaryDirectory() as d, patch.object(m, 'DATA_DIR', Path(d)), \
                patch.object(pred_api, '_post', side_effect=forbidden) as api, patch.object(m, 'http_get', return_value=('<html></html>', 200, 0.1)):
            counts = []
            for token in ('set-a', 'set-a', 'set-b', 'set-a', 'set-b'):
                m.pred_source_fetch({'PRED_API_TOKEN': token})('https://pred.gg/heroes')
                counts.append(api.call_count)
            self.assertEqual(counts, [1, 1, 2, 2, 2])
            # A file written before every refusal was kept, or a damaged one, is still read safely.
            stop = Path(d) / 'pred-api-denied.json'
            old = {'fingerprint': m.pred_api_fingerprint({'PRED_API_TOKEN': 'set-c'})}
            for saved, denied in ((old, True), ([1], False), ({'denied': [5, {'fingerprint': 7}]}, False)):
                stop.write_text(json.dumps(saved), encoding='utf8')
                self.assertEqual(bool(m.pred_source_fetch({'PRED_API_TOKEN': 'set-c'}).api_failed), denied, saved)


class MalformedAnswers(unittest.TestCase):
    def test_an_api_answer_of_the_wrong_shape_falls_back_and_is_recorded(self):
        # Muse review of PR #241 at 7089622: a list, or a text error, raised AttributeError past the fallback.
        for body in ([1], 'x', None, {'errors': ['text']}, {'errors': 'text'}, {'errors': {'message': 'x'}}, {'data': []}, {'data': {'heroes': 5}}, {'data': {'heroes': [5]}}):
            with self.subTest(body=body), patch.object(m, 'pred_api_approved', return_value=True), tempfile.TemporaryDirectory() as d, \
                    patch.object(m, 'DATA_DIR', Path(d)), patch.object(pred_api, '_post', lambda payload, headers, **kw: (200, json.dumps(body).encode())), \
                    patch.object(m, 'http_get', return_value=('<html></html>', 200, 0.1)) as public:
                fetch = m.pred_source_fetch({'PRED_API_TOKEN': TOKEN})
                self.assertEqual(fetch('https://pred.gg/heroes')[0], '<html></html>')
                self.assertEqual((public.call_count, len(fetch.api_failed)), (1, 1))
                self.assertIsNotNone(m.pred_api_health(fetch))


class PublicPageErrors(unittest.TestCase):
    def test_server_text_in_an_embedded_answer_is_never_repeated(self):
        # Codex verify of PR #241 (VERIFY-7 e): these messages reach the public bundle's errors.
        page = lambda outer: '<script type="application/json" data-sveltekit-fetched>' + json.dumps(outer) + '</script>'
        for outer in ({'status': 200, 'body': json.dumps({'errors': [{'message': 'fixture-sentinel'}]})}, {'status': 'fixture-sentinel', 'body': '{}'}):
            with self.subTest(outer=outer), self.assertRaises(ValueError) as caught:
                m.pred_payloads(page(outer))
            self.assertNotIn('fixture-sentinel', str(caught.exception))
        with self.assertRaisesRegex(ValueError, 'returned 403'):
            m.pred_payloads(page({'status': 403, 'body': '{}'}))


if __name__ == '__main__':
    unittest.main()
