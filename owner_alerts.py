"""Offline owner-email preview from existing watchdog/observer signals. No transport."""
import argparse
import datetime as dt
import json
from pathlib import Path

from watchdog import check, utc, when_text


def plan(snapshot, previous, now):
    """Return one email preview and proposed memory; never collect, dispatch or persist.

    The caller supplies saved records from the existing reporting path. Incomplete
    coverage may report trouble, but cannot clear a previously reported problem.
    Memory is a proposal: a future private sender must commit it only after delivery.
    """
    manifest = snapshot.get('manifest')
    problems = check(manifest, snapshot.get('review_index'), now)
    # An outside observer supplies this signal; this module never polls run history.
    problems += snapshot.get('observer_problems') or []
    current = {p['id']: p for p in problems}
    old = set((previous or {}).get('active') or [])
    complete = snapshot.get('coverage_complete') is True and isinstance(manifest, dict)
    active = set(current) | (old if not complete else set())
    last = utc((previous or {}).get('notified_at'))
    due = bool(active) and (last is None or now - last >= dt.timedelta(hours=24))
    changed = active != old
    if not changed and not due:
        return None, dict(previous or {})
    if not active and not old:
        return None, dict(previous or {})

    lines = ['Private owner email preview; delivery is disabled.']
    if active:
        lines.append('Data needs attention: ' + ', '.join(sorted(active)) + '.')
    else:
        lines.append('The previously reported problems cleared in a complete check.')
    if not complete:
        lines.append('Coverage incomplete; recovery is unverified.')
    for pid in sorted(current):
        p = current[pid]
        lines += [p['summary'], p.get('next_attempt') or 'Next attempt unknown.']
    m = manifest or {}
    for rank, cohort in sorted((m.get('cohorts') or {}).items()):
        core = (cohort.get('health') or {}).get('core_statistics') or {}
        lines.append('%s: last good patch %s; statistics %s; source %s.' % (
            cohort.get('label') or rank, cohort.get('patch') or 'unknown',
            when_text(core.get('updated_at')), core.get('source') or 'unknown'))
    for source, reason in sorted((m.get('source_pauses') or {}).items()):
        lines.append('Intentional source hold: %s (%s); source recovery is not claimed.' % (source, reason))
    retry = m.get('required_retry') or {}
    if retry.get('pending'):
        lines.append('Temporary retry pending at %s; this is not source recovery.' % when_text(retry.get('next_at')))
    lines.append('A data delay does not establish a site outage; a green run does not establish source recovery.')
    for ref in snapshot.get('references') or []:
        # Only explicit public GitHub run/issue references, never arbitrary URLs or raw errors.
        if ref.startswith('https://github.com/') and ('/actions/runs/' in ref or '/issues/' in ref):
            lines.append('Evidence: ' + ref)
    lines.append('Owner action: inspect the linked failing run or issue; preserve source holds and access stops.')
    if active:
        lines.append('No notice per retry; unchanged continuing problems get one reminder after 24 hours.')
    notice = {'channel': 'email', 'delivery_enabled': False,
              'subject': 'Predecessor: ' + ('data needs attention' if active else 'reported problems cleared'),
              'body': '\n'.join(lines)}
    return notice, {'active': sorted(active), 'notified_at': now.isoformat()}


def preview(snapshot, previous, now, recipient):
    """Restrict the demonstration to reserved synthetic recipients. No send method."""
    if not recipient.endswith('@example.invalid') or any(c in recipient for c in '\r\n,; '):
        raise ValueError('Use one synthetic @example.invalid recipient; delivery is disabled')
    notice, state = plan(snapshot, previous, now)
    if notice:
        notice['to'] = recipient
    return {'email_preview': notice, 'proposed_state': state}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--snapshot', required=True, type=Path)
    parser.add_argument('--state', type=Path)
    parser.add_argument('--now', required=True, help='fixture UTC time')
    parser.add_argument('--recipient', default='will@example.invalid')
    args = parser.parse_args(argv)
    now = utc(args.now)
    if now is None:
        parser.error('--now must be an ISO timestamp')
    result = preview(json.loads(args.snapshot.read_text()),
                     json.loads(args.state.read_text()) if args.state else {}, now, args.recipient)
    print(json.dumps(result, indent=2))
    return result


if __name__ == '__main__':
    main()
