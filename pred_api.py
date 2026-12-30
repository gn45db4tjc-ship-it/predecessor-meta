"""Pred.gg GraphQL API client, prepared ahead of API access (26 Sep 2026). Wired into collection through
predecessor_meta.pred_source_fetch, which falls back to public pages on any API error; inert until PRED_API_* secrets
are set (none are, as of 2 Oct 2026).

Why: the website's Pred.gg sample currently comes only from the Windows collector, which reads Pred.gg's public pages.
The cloud collector cannot, so the reviewed tiers depend on Will's PC being on. Will has asked Pred.gg (Omeda City
Discord) for a registered API application and permission to show its statistics publicly. Until Pred.gg answers,
this module is groundwork only.

What is known (checked against https://pred.gg/gql without a key):
  - The catalog query below answers anonymously and returns the same data the /heroes page embeds (heroes, the
    NewestVersion alias, versions, items, ratings with ranks, Eternal categories).
  - The statistics query below is well formed (a misspelt field is rejected by name), and every statistic field is
    refused with "Forbidden": statistics need an authorized application.
  - Applications are OAuth-style (clientId, clientSecret, confidential, scopes); Mutation.authorize(clientId, scope,
    consent) returns a token. Pred.gg's own client sends "Authorization: Bearer <access token>" to /gql and gets
    tokens from /api/oauth2/token (checked 27 Sep 2026); those tokens expire, so token_for_run() exchanges
    application credentials each run. Whether Pred.gg allows the client-credentials grant is NOT confirmed yet.

Design: page_fetch() answers the exact URLs the collector already requests (PRED_BASE + '/heroes' and
pred_stats_url(cohort, role)) with the API's result wrapped as the page's embedded response, so pred_payloads,
pred_catalog, pred_cohort and pred_parse_stats run unchanged and keep all their checks (cohort echo, hero join,
counts). Wiring later is one argument: attach_scoped_statistics(bundle, fetch=pred_api.page_fetch).

Live re-check (nine small requests, no key):  python -B pred_api.py --validate
"""
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API_URL = 'https://pred.gg/gql'
PRED_BASE = 'https://pred.gg'
USER_AGENT = 'PredecessorMetaTool (free non-commercial planning site; https://github.com/gn45db4tjc-ship-it/predecessor-meta)'
TOKEN_ENV = 'PRED_API_TOKEN'
# OAuth 2 token endpoint used by pred.gg's own sign-in (authorization_code with PKCE, refresh_token); read from its
# public client on 27 Sep 2026. Its access tokens expire, so a daily job exchanges application credentials per run.
TOKEN_URL = PRED_BASE + '/api/oauth2/token'
CLIENT_ENV = ('PRED_API_CLIENT_ID', 'PRED_API_CLIENT_SECRET')

# Mirrors the fields of the catalog response embedded in https://pred.gg/heroes.
CATALOG_QUERY = """query PredMetaCatalog {
  heroes { id name slug data { id name displayName icon altDisplayName classes roles hero { id slug } } }
  NewestVersion: version { id }
  versions { id name patchType releaseDate }
  items { id name slug data { id displayName icon smallIcon rarity } }
  ratings { id group name suffix startTime endTime ranks { id abbreviation divisionIdx icon name ratingMax ratingMin tierIdx tierName } }
  eternalCategories { id name data { id displayName perks { id name displayName } } }
}"""

# Mirrors the statistics response embedded in https://pred.gg/heroes?versions=..&gameMode=..&ranks=..&role=..
# The alias keeps pred_parse_stats unchanged; the echoed filter is what it checks against the requested cohort.
STATS_QUERY = """query PredMetaStats($versions: [ID!], $gameModes: [GameMode!], $ranks: [ID!], $roles: [Role!]) {
  heroes {
    id slug data { id displayName roles }
    currentBalanceStatistic: generalStatistic(filter: {versions: $versions, gameModes: $gameModes, ranks: $ranks, roles: $roles}) {
      filter { versions gameModes ranks roles }
      result { matchesPlayed matchesWon matchesBanned }
    }
  }
}"""


# Per-hero page queries, generated from the responses Pred.gg embeds in its own pages and validated live (see the file's note).
QUERIES = {k: v for k, v in json.loads((Path(__file__).with_name('pred_api_queries.json')).read_text(encoding='utf-8')).items() if not k.startswith('_')}


class PredApiError(ValueError):
    """The API answered with errors other than a missing authorization. `code` is the HTTP status the API answered
    with, when there was one: diagnostics report it from here, never from text (Codex verify of PR #241, VERIFY-4 e)."""

    def __init__(self, message='', status=None):
        super().__init__(message)
        self.code = status if isinstance(status, int) and not isinstance(status, bool) else None


class PredApiUnauthorized(PredApiError):
    """Statistics were refused ("Forbidden"): no, or an insufficient, application token."""


def read_json(raw):
    """json.loads, with an answer nested too deeply read as malformed (ValueError) instead of a RecursionError."""
    try:
        return json.loads(raw)
    except RecursionError:
        raise ValueError('Pred.gg API: response is nested too deeply') from None


def token_from_environment(environ=None):
    """The application token, from a GitHub Actions secret or the Windows collector's private state. Never logged."""
    value = (environ if environ is not None else os.environ).get(TOKEN_ENV, '').strip()
    return value or None


def _post(body, headers, timeout=60, url=API_URL):
    request = urllib.request.Request(url, data=body, headers=headers, method='POST')
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.status, response.read()


OAUTH_ERRORS = ('invalid_request', 'invalid_client', 'invalid_grant', 'unauthorized_client', 'unsupported_grant_type', 'invalid_scope')


def client_credentials_token(client_id, client_secret, *, post=None):
    """Exchange application credentials for an access token (OAuth 2 client-credentials grant). The secret is sent only
    to Pred.gg's token endpoint and never appears in an error.

    ASSUMPTION until Pred.gg confirms: that a confidential application may use this grant, and HTTP Basic client
    authentication (RFC 6749 section 2.3.1, which token endpoints must support)."""
    basic = base64.b64encode((urllib.parse.quote(client_id, safe='') + ':' + urllib.parse.quote(client_secret, safe='')).encode()).decode()
    headers = {'Content-Type': 'application/x-www-form-urlencoded', 'Accept': 'application/json', 'User-Agent': USER_AGENT,
               'Authorization': 'Basic ' + basic}
    body = urllib.parse.urlencode({'grant_type': 'client_credentials'}).encode()
    try:
        status, raw = (post or (lambda b, h: _post(b, h, url=TOKEN_URL)))(body, headers)
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read() or b'{}'
    try:
        payload = read_json(raw)
    except ValueError:
        payload = {}
    if status != 200:
        # The status always, and the body's error only when it is one of OAuth's own codes (RFC 6749 section 5.2):
        # the body is the server's text, and it once replaced the status in the diagnostics (VERIFY-4 e). Published
        # diagnostics carry the type and `code` only (predecessor_meta.api_failure_detail).
        code = payload.get('error') if isinstance(payload, dict) else None
        named = ', ' + code if isinstance(code, str) and code in OAUTH_ERRORS else ''
        if status not in (400, 401, 403):
            # An outage or a rate limit (5xx, 429) says nothing about the credentials. Read as a refusal, it was saved
            # and the API stayed unused until the credentials changed.
            raise PredApiError('Pred.gg token endpoint returned HTTP ' + str(status) + named, status=status)
        raise PredApiUnauthorized('Pred.gg refused the application credentials (HTTP ' + str(status) + named + ')', status=status)
    token = payload.get('access_token') if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token.strip() or str(payload.get('token_type', 'bearer')).lower() != 'bearer':
        raise PredApiError('Pred.gg token response has no bearer access token')
    return token.strip()


def token_for_run(environ=None, *, post=None):
    """One access token for a collection run: PRED_API_TOKEN as given, else an exchange of PRED_API_CLIENT_ID and
    PRED_API_CLIENT_SECRET. None when neither is configured."""
    environ = environ if environ is not None else os.environ
    direct = token_from_environment(environ)
    if direct:
        return direct
    client_id, client_secret = (environ.get(k, '').strip() for k in CLIENT_ENV)
    if client_id and client_secret:
        return client_credentials_token(client_id, client_secret, post=post)
    return None


def graphql(query, variables=None, *, token=None, post=None):
    """Run one query. Returns its data; any error fails loudly, and "Forbidden" is reported as unauthorized."""
    headers = {'Content-Type': 'application/json', 'User-Agent': USER_AGENT}
    if token:
        headers['Authorization'] = 'Bearer ' + token  # The scheme pred.gg's own client sends to /gql (checked 27 Sep 2026).
    try:
        status, raw = (post or _post)(json.dumps({'query': query, 'variables': variables or {}}).encode('utf-8'), headers)
    except urllib.error.HTTPError as error:
        status, raw = error.code, b''
    if status in (401, 403):
        # An expired or revoked token is a refusal, remembered like refused credentials (audit #239 F8), not an
        # outage that every later adapter asks again.
        raise PredApiUnauthorized('Pred.gg API refused the access token (HTTP ' + str(status) + ')', status=status)
    if status != 200:
        raise PredApiError('Pred.gg API returned HTTP ' + str(status), status=status)
    payload = read_json(raw)
    if not isinstance(payload, dict):
        raise PredApiError('Pred.gg API: response is not an object')
    # HTTP 200 is not success: GraphQL reports refusals in the body. Any "Forbidden" is a denial, even beside other
    # errors (Rocket, 2 Oct 2026: hero.generalStatistic null with "Forbidden" under HTTP 200). Stop on denied fields.
    errors = payload.get('errors') or []
    if errors:
        # An entry, or the whole field, of another shape is still an error, never a crash (Muse review of PR #241).
        errors = errors if isinstance(errors, list) else [errors]
        messages = [str(e.get('message', '')) if isinstance(e, dict) else str(e) for e in errors]
        if any('forbidden' in message.lower() for message in messages):
            raise PredApiUnauthorized('Pred.gg API: statistics need an authorized application (' + str(len(errors)) + ' fields refused)')
        raise PredApiError('Pred.gg API: ' + messages[0])
    if not isinstance(payload.get('data'), dict):
        raise PredApiError('Pred.gg API: response has no data')
    denied = sorted(_null_statistics(payload['data']))
    if denied:
        # A statistics field returned null without an error is withheld, never an empty sample.
        raise PredApiUnauthorized('Pred.gg API: statistics withheld (' + ', '.join(denied[:3]) + ' returned null)')
    return payload['data']


def _null_statistics(value, path=''):
    """Paths of statistics fields (generalStatistic and its aliases) that came back null."""
    if isinstance(value, dict):
        for k, v in value.items():
            here = path + '.' + k if path else k
            if v is None and 'statistic' in k.lower():
                yield here
            else:
                yield from _null_statistics(v, here)
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from _null_statistics(v, path + '[%d]' % i)


def stats_variables(url):
    """Translate a pred_stats_url() into query variables. Anything else is refused rather than guessed."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme + '://' + parts.netloc != PRED_BASE or parts.path != '/heroes':
        raise ValueError('pred_api: not a Pred.gg hero statistics URL: ' + url)
    query = urllib.parse.parse_qs(parts.query, strict_parsing=True)
    if set(query) - {'versions', 'gameMode', 'ranks', 'role'} or not {'versions', 'gameMode', 'ranks'} <= set(query):
        raise ValueError('pred_api: unexpected statistics filters: ' + url)
    split = lambda key: [v for v in query[key][0].split(',') if v]
    variables = {'versions': split('versions'), 'gameModes': [query['gameMode'][0]], 'ranks': split('ranks'), 'roles': None}
    if 'role' in query: variables['roles'] = [query['role'][0].upper()]
    return variables


HERO_PAGE = re.compile(r'/heroes/([a-z0-9-]+)(/hero|/counters|/items)?')


def route(url):
    """Map a collector URL to (query, variables, hero slug or None). Unknown routes are refused rather than guessed.

    Hero pages use every requested version for observations and the newest one for kit definitions, like pred_cohort.
    """
    parts = urllib.parse.urlsplit(url)
    if parts.scheme + '://' + parts.netloc != PRED_BASE or parts.fragment:
        raise ValueError('pred_api: not a Pred.gg URL: ' + url)
    if parts.path == '/heroes':
        return (CATALOG_QUERY, {}, None) if not parts.query else (STATS_QUERY, stats_variables(url), None)
    query = urllib.parse.parse_qs(parts.query, strict_parsing=True) if parts.query else {}
    if parts.path in ('/items', '/eternals'):
        if set(query) != {'version'}: raise ValueError('pred_api: definitions need exactly one version: ' + url)
        return QUERIES['items' if parts.path == '/items' else 'eternals'], {'definitionVersion': query['version'][0]}, None
    match = HERO_PAGE.fullmatch(parts.path)
    if not match: raise ValueError('pred_api: unsupported Pred.gg page: ' + url)
    slug, page = match.group(1), (match.group(2) or '/overview')[1:]
    stats = stats_variables(PRED_BASE + '/heroes?' + parts.query)
    if (page == 'hero') != (stats['roles'] is None): raise ValueError('pred_api: role filter does not fit this page: ' + url)
    name = {'hero': 'kit', 'overview': 'overview', 'counters': 'counters', 'items': 'hero_items'}[page]
    variables = {'slug': slug, **stats, 'definitionVersion': max(stats['versions'], key=int)}
    used = QUERIES[name].split('{', 1)[0]
    return QUERIES[name], {k: v for k, v in variables.items() if '$' + k + ':' in used}, slug


def _icons(value):
    if isinstance(value, dict):
        for k, v in value.items():
            if k in ('icon', 'smallIcon') and isinstance(v, str) and re.fullmatch(r'[0-9a-f]{8,}', v): yield v
            else: yield from _icons(v)
    elif isinstance(value, list):
        for v in value: yield from _icons(v)


def page_fetch(url, *, token=None, post=None):
    """Drop-in for http_get / PredPages(fetch=...) on the collector's Pred.gg URLs: (page_html, status, seconds).

    The API data is wrapped like the page's embedded response, so pred_payloads and every downstream check apply
    unchanged. The API has no navigation or image markup, so the page also carries the links the collector follows
    (hero routes named by the API's own slugs) and image URLs in Pred.gg's observed '/assets/<icon>_64.webp' form;
    if that naming ever differs, images degrade to names as the site already allows.
    """
    started = time.perf_counter()
    token = token if token is not None else token_from_environment()
    query, variables, slug = route(url)
    data = graphql(query, variables, token=token, post=post)
    embedded = json.dumps({'status': 200, 'statusText': 'OK', 'headers': {}, 'body': json.dumps({'data': data})})
    # pred_payloads reads the script body as JSON without unescaping, so only a closing tag is neutralised ("<\/" is valid JSON).
    page = ['<script type="application/json" data-sveltekit-fetched data-url="/gql">' + embedded.replace('</', '<\\/') + '</script>']
    slugs = [slug] if slug else ([h['slug'] for h in data.get('heroes') or [] if re.fullmatch(r'[a-z0-9-]+', str(h.get('slug')))] if query == CATALOG_QUERY else [])
    for s in slugs:
        page += ['<a href="/heroes/%s%s"></a>' % (s, suffix) for suffix in ('', '/hero', '/counters', '/items')]
    page += ['<img src="%s/assets/%s_64.webp">' % (PRED_BASE, icon) for icon in sorted(set(_icons(data)))]
    return ''.join(page), 200, round(time.perf_counter() - started, 3)


def validate_live():
    """Nine anonymous requests: the catalog answers, statistics are refused for authorization only, a misspelt field
    is rejected by name (proof that the statistics query itself is valid), and each per-hero page query either answers
    (kit, item and Eternal definitions) or is refused for authorization only (builds, items, matchups)."""
    catalog = graphql(CATALOG_QUERY)
    print('catalog ok:', len(catalog['heroes']), 'heroes; newest version', catalog['NewestVersion'])
    variables = {'versions': [catalog['NewestVersion']['id']], 'gameModes': ['RANKED'], 'ranks': None, 'roles': ['JUNGLE']}
    try:
        graphql(STATS_QUERY, variables)
        print('statistics: ANSWERED without a key (unexpected; access rules changed)')
    except PredApiUnauthorized as error:
        print('statistics: refused for authorization only, as expected:', error)
    try:
        graphql(STATS_QUERY.replace('matchesBanned', 'matchesBannedMisspelt'), variables)
    except PredApiUnauthorized:
        print('control: NOT rejected as invalid (validation is not running first; re-check the control)')
    except PredApiError as error:
        print('control: misspelt field rejected by name, as expected:', error)
    # Per-hero pages: definitions answer anonymously; observations are refused for authorization only.
    newest = catalog['NewestVersion']['id']
    cohort = 'versions=' + newest + '&gameMode=RANKED&ranks=' + ','.join(r['id'] for g in catalog['ratings'] for r in g['ranks'][:1])
    for url in ('/heroes/valmont/hero?' + cohort, '/items?version=' + newest, '/eternals?version=' + newest,
                '/heroes/valmont?' + cohort + '&role=MIDLANE', '/heroes/valmont/items?' + cohort + '&role=MIDLANE',
                '/heroes/valmont/counters?' + cohort + '&role=MIDLANE'):
        query, variables, _ = route(PRED_BASE + url)
        try:
            data = graphql(query, variables)
            print(url.split('?')[0] + ': answered (' + str(len(json.dumps(data))) + ' bytes)')
        except PredApiUnauthorized as error:
            print(url.split('?')[0] + ': refused for authorization only:', error)


if __name__ == '__main__':
    if sys.argv[1:] == ['--validate']:
        validate_live()
    else:
        print(__doc__)
