"""Public source-build identity only; never inspect machine state or credentials."""
import hashlib
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# Only reader code and its queries. Publisher or check-in edits must not change reader identity.
FILES = ('predecessor_meta.py', 'patch_support.py', 'pred_api.py', 'pred_api_queries.json')


def identity(tool_version, root=ROOT):
    """Fingerprint named source files consistently across LF and CRLF checkouts."""
    rows = {}
    try:
        for name in FILES:
            source = (root / name).read_bytes().replace(b'\r\n', b'\n')
            rows[name] = hashlib.sha256(source).hexdigest()
    except OSError:
        return None
    digest = hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return {'schema': 1, 'tool_version': tool_version, 'source_sha256': digest}


def validated(value):
    if not isinstance(value, dict) or set(value) != {'schema', 'tool_version', 'source_sha256'}:
        return None
    if (type(value['schema']) is not int or value['schema'] != 1
            or not isinstance(value['tool_version'], str)
            or not re.fullmatch(r'[0-9A-Za-z._-]{1,40}', value['tool_version'])
            or not isinstance(value['source_sha256'], str)
            or not re.fullmatch(r'[0-9a-f]{64}', value['source_sha256'])):
        return None
    return dict(value)


def report(value, expected):
    build = validated(value)
    status = 'unknown' if build is None or expected is None else ('matches-source' if build == expected else 'different-source')
    detail = {'unknown': 'build unknown; source-reader fixes unverified',
              'matches-source': 'self-reported build matches current source readers',
              'different-source': 'self-reported build differs from current source readers; source-reader fixes unverified'}[status]
    text = 'Windows collector: ' + detail
    if build:
        text += ' (app %s, source %s)' % (build['tool_version'], build['source_sha256'][:12])
    return {'build': build, 'build_status': status, 'build_summary': text + '. Check-in is not a successful full collection.'}
