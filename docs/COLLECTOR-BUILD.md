# Collector build reporting (PRED-M17)

At the 17 Dec 2026 read, GitHub's releases collection was empty (and latest
release returned 404). Main is `4042643`, app version 2.59.0; #259 and #263
changed the source readers without establishing an installed build. The saved
`data-updates/collector.json` receipt has check and full-attempt timestamps but
no build identity. The installed collector remains unknown; no PC was inspected.

New exports include only app version and a deterministic digest of the named
source files in `collector_build.FILES`. No Git config, machine name, path,
settings or credentials are read. The importer rejects identities with missing,
malformed or extra fields and reports the build as unknown. The collector
reports its own version and digest. A match cannot prove which code ran.
A difference cannot establish age or whether a particular fix is missing.

The publication manifest and freshness text show this diagnosis independently
of check-in time and each rank's collection result/source dates. A current
check-in does not assert a successful full collection. Only a recent check-in
with a matching build qualifies for the existing daily grace period.

Valid Windows data keeps its source dates, provenance and per-rank results
even when the build is unknown or different. Only a reported version and
digest matching the current readers can advance the cloud's full-attempt time
and duration. The same rule applies on replay. The existing checks for newer
times, accepted bundles, checksums, source dates and patches still apply.
The cloud stays on schedule when the PC is absent or the build cannot be matched.

Replay the receipt/export/import/publication entry points with synthetic data:

```sh
python -B -m unittest discover -s tests -p 'test_static_collector_build.py' -v
```

No installer, self-update, owner-PC run or executable release is included.
Installing this source in a collector still needs Will's separate approval.
