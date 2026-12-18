# Independent current verification (PRED-M18)

`fetch_official` still requires a freshly read current article, matching link and
heading, released wording, existing publisher hotfix checks and existing patch
ordering. SourceBlocked still stops requests. Known lower patch discovery still
refuses; #253's rollback question is unchanged.

After a current article is independently verified, an unavailable preceding
article first uses the existing fingerprint-validated, dated saved-copy path.
Without such a copy, only `comparison` is unavailable. No placeholder article,
fingerprint, guessed prior version or still-older substitute is created. The
current article's factual change bullets and embedded dated hotfixes remain.
The patch summary carries the independent comparison status, and enrichment
adds one visible warning without duplicating it on replay.

Review consumers were checked: build-patch eligibility already requires every
recorded article fingerprint; reviewed definitions require their named sources.
General guidance enrichment now compares the complete expected and available
article maps, so losing a required predecessor cannot activate corrections or
current reviewed guidance. No review gate code changed. Historical change lists
only contain available verified articles; missing comparison notes are withheld.

The saved synthetic fixture has current 1.20, embedded 1.20.1, and preceding
1.18 (1.19 was skipped). Replays cover its older 404, available comparison,
failed current fetch, unverified current release, known higher patch refusal,
and withheld comparison-dependent guidance. Existing cache tests still reject
altered text/wrong URLs, never reuse the current article, and stop on access
answers. Before the change the four new probes errored on the older 404/missing
comparison; after the change they pass.

```sh
python -B -m unittest discover -s tests -p 'test_static_patch_comparison.py' -v
python -B -m unittest discover -s tests -p 'test_static_official*.py' -v
```

Offline draft only: no source request, publication or installation was performed.
