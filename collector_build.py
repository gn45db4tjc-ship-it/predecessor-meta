"""Public source-build identity only; never inspect machine state or credentials."""
import hashlib
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# Only reader code and its queries. Publisher or check-in edits must not change reader identity.
FILES = ('predecessor_meta.py', 'patch_support.py', 'pred_api.py', 'pred_api_queries.json')

# Scheduling also depends on collection code and public configuration.
# Exclude owner settings, credentials and release notes.
COLLECTION_FILES = ('static_publish.py', 'local_updater.py')
COLLECTION_KEYS = (
    'schema', 'daily_utc', 'patch_check_hours', 'patch_catchup_hours', 'patch_window_hours',
    'required_retry_hours', 'required_retry_limit', 'pred_retry_hours', 'pred_retry_limit',
    'local_collector_recent_hours', 'local_collector_daily_grace_hours', 'brackets',
    'cloud_collection_paused_reason', 'pred_collection_paused_reason', 'pred_optional',
    'pred_access_mode', 'pred_api_approved',
)


def _fingerprint(root, files, settings=None):
    rows = {}
    for name in files:
        source = (root / name).read_bytes().replace(b'\r\n', b'\n')
        rows[name] = hashlib.sha256(source).hexdigest()
    if settings is not None:
        rows['free_hosting.json'] = settings
    return hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def identity(tool_version, root=ROOT):
    """Fingerprint named source files consistently across LF and CRLF checkouts."""
    try:
        digest = _fingerprint(root, FILES)
    except OSError:
        return None
    return {'schema': 1, 'tool_version': tool_version, 'source_sha256': digest}


def collection_identity(root=ROOT):
    """Fingerprint the public collection rules separately, ignoring JSON formatting and commentary."""
    try:
        config = json.loads((root / 'free_hosting.json').read_text(encoding='utf8'))
        if not isinstance(config, dict):
            return None
        return _fingerprint(root, COLLECTION_FILES, {key: config[key] for key in COLLECTION_KEYS})
    except (OSError, ValueError, KeyError):
        return None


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


def current_report(collector, tool_version):
    """Recompute both comparisons from the receipt, including on replay and restore."""
    return report(collector.get('build'), identity(tool_version),
                  collector.get('collection_sha256'), collection_identity())


def matches_collection(report):
    return (report.get('build_status') == 'matches-source'
            and report.get('collection_status') == 'matches-rules')


def report(value, expected, rules=None, expected_rules=None):
    build = validated(value)
    status = 'unknown' if build is None or expected is None else ('matches-source' if build == expected else 'different-source')
    detail = {'unknown': 'build unknown; source-reader fixes unverified',
              'matches-source': 'self-reported build matches current source readers',
              'different-source': 'self-reported build differs from current source readers; source-reader fixes unverified'}[status]
    text = 'Windows collector: ' + detail
    if build:
        text += ' (app %s, source %s)' % (build['tool_version'], build['source_sha256'][:12])
    if not isinstance(rules, str) or not re.fullmatch(r'[0-9a-f]{64}', rules):
        rules = None
    if rules is None or expected_rules is None:
        rule_status = 'unknown'
        text += '. The collection rules are unknown'
    elif rules == expected_rules:
        rule_status = 'matches-rules'
        text += '. Reported collection rules match'
    else:
        rule_status = 'different-rules'
        text += '. Reported collection rules differ'
    return {'build': build, 'build_status': status, 'collection_sha256': rules, 'collection_status': rule_status,
            'build_summary': text + '. Check-in is not a successful full collection.'}
