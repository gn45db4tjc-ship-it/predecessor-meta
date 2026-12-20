"""Render a static preview site from saved bundles. No network, no date changes.

Used by the browser regression suites locally and in CI:

    python -B tests/stage_preview.py                       # the committed gold seed
    python -B tests/stage_preview.py --seed a.json --seed b.json.gz --output qa/six-site --state-dir qa/six-state

Each seed is a dated snapshot (plain or gzipped JSON). The publisher's own preview mode renders it
exactly as collected: it marks the publication as a preview and never claims a source was checked now.
Seeds are only read; nothing is written outside the repository's ignored qa/ folder.

The committed gold seed was collected on live patch 1.16.4. By default it is staged with the dated review
packet that matches it (tests/fixtures/reviewed-guidance-2.33.0.json.gz, the 14 Sep 1.16.4 review as
released in 2.33.0), so its historical probes keep a coherent reviewed state after the current packet moved
to 1.17. Explicit seeds use the current reviewed_guidance.json. --packet overrides either choice.
"""
import argparse
import gzip
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import collector_build  # noqa: E402
import static_publish as publication  # noqa: E402


HISTORICAL_PACKET = ROOT / 'tests' / 'fixtures' / 'reviewed-guidance-2.33.0.json.gz'


def stage(output, state_dir, seeds=(), packet=None, *, collector=None):
    output, state_dir = Path(output).resolve(), Path(state_dir).resolve()
    if packet is None:
        packet = 'current' if seeds else 'historical'
    seeds = [Path(s) for s in seeds] or [ROOT / 'public-seed-gold.json.gz']
    for folder in (output, state_dir):
        # Only ever write or clear folders inside the repository's ignored qa/ area.
        if ROOT / 'qa' not in folder.parents:
            raise SystemExit('Refusing to write outside qa/: ' + str(folder))
        if folder.exists():
            shutil.rmtree(folder)
    if collector is not None:
        # Seed only a check-in. The publisher derives the public status and summary.
        receipt = {'checked_at': '2026-12-01T00:00:00Z', 'status': 'connected'}
        if collector in ('current', 'different'):
            receipt['collection_sha256'] = collector_build.collection_identity()
        if collector == 'current':
            receipt['build'] = collector_build.identity(publication.base.VERSION)
        elif collector == 'different':
            # A valid identity from the same app version with a different reader digest.
            receipt['build'] = {'schema': 1, 'tool_version': publication.base.VERSION, 'source_sha256': '0' * 64}
        publication.write_json(state_dir / 'publication.json',
                               {'schema': 1, 'attempts': {}, 'local_collector': receipt})
    with tempfile.TemporaryDirectory() as tmp:
        plain = []
        for index, seed in enumerate(seeds):
            raw = seed.read_bytes()
            target = Path(tmp) / ('seed-%d.json' % index)
            target.write_bytes(gzip.decompress(raw) if raw[:2] == b'\x1f\x8b' else raw)
            plain.append(target)
        override = None
        if packet != 'current':
            source = HISTORICAL_PACKET if packet == 'historical' else Path(packet)
            raw = source.read_bytes()
            override = Path(tmp) / 'reviewed_guidance.json'
            override.write_bytes(gzip.decompress(raw) if raw[:2] == b'\x1f\x8b' else raw)
        previous = publication.base.GUIDANCE_PACKET_OVERRIDE
        publication.base.GUIDANCE_PACKET_OVERRIDE = override
        try:
            manifest = publication.run(state_dir, output, preview_seeds=plain)
        finally:
            publication.base.GUIDANCE_PACKET_OVERRIDE = previous
    available = sorted(k for k, v in manifest['cohorts'].items() if v.get('status') == 'available')
    return {'output': str(output), 'available': available,
            'generated_at': {k: manifest['cohorts'][k].get('generated_at') for k in available}}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'qa' / 'audit-site')
    parser.add_argument('--state-dir', type=Path, default=ROOT / 'qa' / 'audit-state')
    parser.add_argument('--seed', type=Path, action='append', default=[], help='bundle JSON or .json.gz; repeat for several brackets')
    parser.add_argument('--packet', default=None, help="'current', 'historical' or a packet path (default: historical for the committed seed, current otherwise)")
    parser.add_argument('--collector', choices=('unknown', 'current', 'different'), help='stage a synthetic collector check-in')
    args = parser.parse_args()
    print(json.dumps(stage(args.output, args.state_dir, args.seed, args.packet, collector=args.collector)))
