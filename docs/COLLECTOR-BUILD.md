# Collector build reporting (PRED-M17)

At the 17 Dec 2026 read, GitHub's releases collection was empty (and latest
release returned 404). Main is `4042643`, app version 2.59.0; #259 and #263
changed the source readers without establishing an installed build. The saved
`data-updates/collector.json` receipt has check and full-attempt timestamps but
no build identity. The installed collector remains unknown; no PC was inspected.

New exports include only app version and a deterministic digest of the named
source files in `collector_build.FILES`. No Git config, machine name, path,
settings or credentials are read. The importer validates the bounded identity;
legacy/malformed identity is unknown. A different digest means different source,
not proof of age or missing a particular fix. Matching current source includes
the reader fixes in that source, but is self-reported provenance, not attestation.

The publication manifest and freshness text show this diagnosis independently
of check-in time and each rank's collection result/source dates. A current
check-in does not assert a successful full collection. Unknown or different
source cannot cause the cloud's daily grace wait; a matching recent collector
retains the bounded existing grace. The cloud still publishes eligible sources
when the PC is absent; Windows-only optional sources keep their own status,
date and provenance. Digest, source-date and patch import checks are unchanged.

Replay the receipt/export/import/publication entry points with synthetic data:

```sh
python -B -m unittest discover -s tests -p 'test_static_collector_build.py' -v
```

No installer, self-update, owner-PC run or executable release is included.
Installing this source in a collector still needs Will's separate approval.
