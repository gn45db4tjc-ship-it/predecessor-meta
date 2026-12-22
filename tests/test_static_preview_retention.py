"""Superseded preview bundles are pruned (Dec 2026).

The Windows collector renders into the same .local-publisher/preview folder every three hours and
render_site never removed a checksum-named file, so about 39,000 superseded files (21 GB) piled up.
render_site now removes a file the new manifest does not name once it is more than BUNDLE_KEEP_DAYS old. A
named file, a recent one, a file with any name render_site does not write, a symlink and a directory are never
removed, and a file that cannot be inspected or removed is skipped without stopping the others (PR #261 verify 2)."""
import copy, hashlib, os, subprocess, tempfile, time, unittest
from pathlib import Path
from unittest import mock

import static_publish as s
from test_static_publish import bundle, official

DAY = 86400


class PreviewRetention(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.state, self.out = root / 'state', root / 'site'
        published = copy.deepcopy(bundle())
        # Per-hero evidence, so a render also writes <rank>-hero-<slug>-<sha256>.json files.
        for hero in published['heroes'].values():
            hero['tag_evidence'] = {'note': 'fixture'}
        s.retain_success(published, self.state)

    def tearDown(self):
        self.tmp.cleanup()

    def render(self):
        return s.render_site(self.state, self.out, {'patch_check': s.patch_summary(official())})

    def plant(self, name, age_days):
        path = self.out / 'bundles' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'{}')
        stamp = time.time() - age_days * DAY
        os.utime(path, (stamp, stamp))
        return path

    def named(self, manifest):
        return {Path(u).name for u in s.manifest_bundle_urls(manifest['cohorts'])}

    def test_old_unnamed_files_go_and_everything_the_manifest_names_stays(self):
        self.render()
        old_full = self.plant('gold-' + 'a' * 64 + '.json', 30)
        old_part = self.plant('gold-hero-the-fey-' + 'b' * 64 + '.json', 8)
        recent = self.plant('gold-core-' + 'c' * 64 + '.json', 2)
        other = self.plant('notes.json', 30)
        folder = self.out / 'bundles' / ('gold-' + 'd' * 64 + '.json')
        folder.mkdir()
        os.utime(folder, (time.time() - 30 * DAY,) * 2)
        manifest = self.render()
        names = self.named(manifest)
        self.assertTrue(names, 'the manifest names its bundle files')
        for name in names:
            self.assertTrue((self.out / 'bundles' / name).is_file(), name + ' is named by the manifest and kept')
        self.assertFalse(old_full.exists(), 'a superseded full bundle past the grace period is removed')
        self.assertFalse(old_part.exists(), 'a superseded evidence file past the grace period is removed')
        self.assertTrue(recent.exists(), 'a page opened on an earlier manifest keeps its files for the grace period')
        self.assertTrue(other.exists(), 'only checksum-named files are ever removed')
        self.assertTrue(folder.is_dir(), 'directories are never removed')

    def test_a_named_file_is_kept_however_old_its_date(self):
        manifest = self.render()
        name = next(iter(self.named(manifest)))
        stamp = time.time() - 365 * DAY
        os.utime(self.out / 'bundles' / name, (stamp, stamp))
        result = s.prune_bundles(self.out, manifest)
        self.assertTrue((self.out / 'bundles' / name).is_file())
        self.assertEqual(result['removed'], 0)

    def test_rendering_again_refreshes_the_named_files_so_the_grace_period_starts_at_the_last_render(self):
        manifest = self.render()
        for name in self.named(manifest):
            os.utime(self.out / 'bundles' / name, (time.time() - 30 * DAY,) * 2)
        self.render()
        for name in self.named(manifest):
            self.assertGreater((self.out / 'bundles' / name).stat().st_mtime, time.time() - DAY)

    def test_an_unavailable_publication_prunes_nothing(self):
        old = self.plant('gold-' + 'e' * 64 + '.json', 30)
        empty = Path(self.tmp.name) / 'empty-state'
        with mock.patch.object(s, 'prune_bundles', wraps=s.prune_bundles) as prune:
            manifest = s.render_site(empty, self.out, {'patch_check': s.patch_summary(official())})
        self.assertFalse(any(c['status'] == 'available' for c in manifest['cohorts'].values()))
        prune.assert_not_called()
        self.assertTrue(old.exists(), 'with nothing to publish the previous files stay')
        # The same old file goes once a publication is available, so the test above is not vacuous.
        with mock.patch.object(s, 'prune_bundles', wraps=s.prune_bundles) as prune:
            self.render()
        prune.assert_called_once()
        self.assertFalse(old.exists())

    def test_pruning_runs_only_after_the_new_manifest_is_written(self):
        old = self.plant('gold-' + 'e' * 64 + '.json', 30)
        seen = []
        def check(out, manifest, now=None, **kw):
            written = s.json.loads((Path(out) / 'manifest.json').read_text(encoding='utf8'))
            seen.append(written == manifest)
            self.assertTrue(old.exists(), 'nothing was removed before the manifest was written')
            return real(out, manifest, now, **kw)
        real = s.prune_bundles
        with mock.patch.object(s, 'prune_bundles', side_effect=check):
            manifest = self.render()
        self.assertEqual(seen, [True], 'prune_bundles saw the manifest already on disk')
        self.assertTrue(manifest['cohorts'])
        self.assertFalse(old.exists())

    def test_a_missing_or_unreadable_bundle_folder_is_safe(self):
        self.assertEqual(s.prune_bundles(Path(self.tmp.name) / 'nowhere', {'cohorts': {}}), {'removed': 0, 'bytes': 0})
        old = self.plant('gold-' + 'e' * 64 + '.json', 30)
        with mock.patch.object(Path, 'iterdir', side_effect=PermissionError('denied')):
            self.assertEqual(s.prune_bundles(self.out, {'cohorts': {}}), {'removed': 0, 'bytes': 0})
        with mock.patch.object(Path, 'is_dir', side_effect=PermissionError('denied')):
            self.assertEqual(s.prune_bundles(self.out, {'cohorts': {}}), {'removed': 0, 'bytes': 0})
        self.assertTrue(old.exists(), 'a folder that cannot be checked or listed is left for the next render')

    def test_a_linked_bundles_folder_is_left_alone(self):
        manifest = self.render()
        old = self.plant('gold-' + '2' * 64 + '.json', 30)
        real_link = Path.is_symlink
        with mock.patch.object(Path, 'is_symlink', lambda p: p.name == 'bundles' or real_link(p)):
            self.assertEqual(s.prune_bundles(self.out, manifest), {'removed': 0, 'bytes': 0})
        if hasattr(Path, 'is_junction'):
            with mock.patch.object(Path, 'is_junction', lambda p: p.name == 'bundles', create=True):
                self.assertEqual(s.prune_bundles(self.out, manifest), {'removed': 0, 'bytes': 0})
        self.assertTrue(old.exists(), 'a bundles folder that is a link or junction is never pruned')
        # Python 3.10 and 3.11 have no Path.is_junction (the installer accepts 3.10): the reparse-point attribute decides.
        reparse = lambda folder: s.FILE_ATTRIBUTE_REPARSE_POINT if folder.name == 'bundles' else 0
        with mock.patch.object(Path, 'is_junction', None, create=True), mock.patch.object(s, 'folder_attributes', reparse):
            self.assertEqual(s.prune_bundles(self.out, manifest), {'removed': 0, 'bytes': 0})
        self.assertTrue(old.exists(), 'a junction is recognised without Path.is_junction')
        with mock.patch.object(Path, 'is_junction', None, create=True), mock.patch.object(s, 'folder_attributes', lambda f: 0x10):
            self.assertEqual(s.prune_bundles(self.out, manifest)['removed'], 1, 'an ordinary folder (directory attribute only) is still pruned')
        self.assertFalse(old.exists())

    def test_a_real_link_or_junction_to_a_folder_is_left_alone(self):
        manifest = self.render()
        old = self.plant('gold-' + '3' * 64 + '.json', 30)
        folder, target = self.out / 'bundles', Path(self.tmp.name) / 'elsewhere'
        folder.rename(target)
        if os.name == 'nt':   # a junction needs no special right on Windows; a symlink does
            subprocess.run(['cmd', '/c', 'mklink', '/J', str(folder), str(target)], check=True, capture_output=True)
        else:
            folder.symlink_to(target, target_is_directory=True)
        try:
            self.assertTrue((folder / old.name).exists(), 'the link reaches the folder')
            self.assertEqual(s.prune_bundles(self.out, manifest), {'removed': 0, 'bytes': 0})
            with mock.patch.object(Path, 'is_junction', None, create=True):
                self.assertEqual(s.prune_bundles(self.out, manifest), {'removed': 0, 'bytes': 0})
            self.assertTrue((target / old.name).exists())
        finally:   # remove the link itself, never what it points to
            os.rmdir(folder) if os.name == 'nt' else folder.unlink()
        target.rename(folder)
        self.assertEqual(s.prune_bundles(self.out, manifest)['removed'], 1, 'the same folder, no longer linked, is pruned')

    def test_the_folder_attributes_are_its_own_not_its_targets(self):
        lstat = mock.Mock(return_value=mock.Mock(st_file_attributes=s.FILE_ATTRIBUTE_REPARSE_POINT | 0x10))
        with mock.patch.object(s.os, 'lstat', lstat):
            self.assertTrue(s.folder_attributes(self.out) & s.FILE_ATTRIBUTE_REPARSE_POINT)
        lstat.assert_called_once_with(self.out)
        with mock.patch.object(s.os, 'lstat', mock.Mock(return_value=object())):
            self.assertEqual(s.folder_attributes(self.out), 0, 'no attributes outside Windows')

    def test_a_bundle_the_manifest_names_outside_its_cohorts_is_kept(self):
        manifest = self.render()
        elsewhere = self.plant('gold-' + '7' * 64 + '.json', 30)
        nested = self.plant('silver-core-' + '6' * 64 + '.json', 30)
        superseded = self.plant('bronze-' + '5' * 64 + '.json', 30)
        manifest = dict(manifest, previous={'gold': 'bundles/' + elsewhere.name}, extra=[{'url': 'bundles/' + nested.name}])
        s.prune_bundles(self.out, manifest)
        self.assertTrue(elsewhere.exists(), 'a bundles/ path anywhere in the manifest keeps its file')
        self.assertTrue(nested.exists())
        self.assertFalse(superseded.exists(), 'an old file the manifest does not name still goes')

    def test_the_grace_period_is_the_seven_days_issue_260_states(self):
        # Fixed numbers, not BUNDLE_KEEP_DAYS: a changed constant must fail here.
        self.assertEqual(s.BUNDLE_KEEP_DAYS, 7)
        manifest = self.render()
        now = s.base.now_utc().timestamp()
        younger = self.plant('gold-' + 'c' * 64 + '.json', 0); os.utime(younger, (now - 6.9 * DAY,) * 2)
        older = self.plant('gold-' + 'd' * 64 + '.json', 0); os.utime(older, (now - 7.1 * DAY,) * 2)
        s.prune_bundles(self.out, manifest)
        self.assertTrue(younger.exists(), 'six days and a bit is inside the grace period')
        self.assertFalse(older.exists(), 'seven days and a bit is past it')

    def test_a_file_exactly_the_grace_period_old_stays_and_one_second_older_goes(self):
        manifest = self.render()
        now = s.base.now_utc()
        edge = self.plant('gold-' + 'f' * 64 + '.json', 0)
        past = self.plant('gold-' + '9' * 64 + '.json', 0)
        cutoff = now.timestamp() - s.BUNDLE_KEEP_DAYS * DAY
        os.utime(edge, (cutoff, cutoff))
        os.utime(past, (cutoff - 1, cutoff - 1))
        s.prune_bundles(self.out, manifest, now)
        self.assertTrue(edge.exists(), 'a file exactly BUNDLE_KEEP_DAYS old is still inside the grace period')
        self.assertFalse(past.exists())

    def test_a_symlink_is_never_removed_even_with_an_old_checksum_name(self):
        manifest = self.render()
        target = Path(self.tmp.name) / 'outside.json'
        target.write_bytes(b'{}')
        link = self.out / 'bundles' / ('gold-' + '8' * 64 + '.json')
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest('symlinks are not available here')
        stamp = time.time() - 30 * DAY
        os.utime(target, (stamp, stamp))
        s.prune_bundles(self.out, manifest)
        self.assertTrue(link.is_symlink(), 'the link stays')
        self.assertTrue(target.exists(), 'and so does what it points to')

    def test_a_file_reported_as_a_symlink_is_never_removed(self):
        # Runs everywhere, including Windows without the right to create symlinks: the link test above may skip there.
        manifest = self.render()
        link = self.plant('gold-' + '4' * 64 + '.json', 30)
        other = self.plant('gold-' + '3' * 64 + '.json', 30)
        real = Path.is_symlink
        with mock.patch.object(Path, 'is_symlink', lambda p: p.name == link.name or real(p)):
            result = s.prune_bundles(self.out, manifest)
        self.assertEqual(result, {'removed': 1, 'bytes': 2})
        self.assertTrue(link.exists(), 'a symlink is never removed, whatever its name and age')
        self.assertFalse(other.exists())

    def test_only_supported_ranks_and_published_parts_are_ever_removed(self):
        # Codex verify of PR #261: a checksum-like name outside the ranks and parts render_site writes stays.
        manifest = self.render()
        keep = [self.plant(name + '-' + 'c' * 64 + '.json', 30) for name in ('notes', 'gold--', 'gold-', 'gold-extra', 'gold-hero-', 'gold-hero-Bad')]
        go = [self.plant(name + '-' + 'e' * 64 + '.json', 30) for name in ('gold', 'paragon-core', 'silver-guide', 'gold-catalog', 'gold-history', 'gold-shared', 'gold-hero-the-fey')]
        s.prune_bundles(self.out, manifest)
        for path in keep:
            self.assertTrue(path.exists(), path.name + ' is not a name render_site writes')
        for path in go:
            self.assertFalse(path.exists(), path.name + ' is a superseded file render_site wrote')

    def test_a_file_that_cannot_be_inspected_never_stops_the_rest(self):
        # Codex verify of PR #261: a permission error on the first look at one file (symlink or file check) must not
        # end the sweep before a later file.
        manifest = self.render()
        for check in ('is_symlink', 'is_file'):
            with self.subTest(check):
                stuck = self.plant('gold-' + '1' * 64 + '.json', 30)
                later = self.plant('gold-' + '2' * 64 + '.json', 30)
                real = getattr(Path, check)
                def refuse(path, *a, **k):
                    if path.name == stuck.name:
                        raise PermissionError('denied')
                    return real(path, *a, **k)
                with mock.patch.object(Path, check, refuse):
                    s.prune_bundles(self.out, manifest)
                self.assertTrue(stuck.exists(), 'the file that could not be inspected is left alone')
                self.assertFalse(later.exists(), 'and the sweep carries on past it')
                stuck.unlink()

    def test_the_name_rule_accepts_every_file_render_site_writes(self):
        manifest = self.render()
        names = self.named(manifest)
        kinds = {'full', 'core', 'hero'} | set(s.projection.PARTS)
        found = set()
        for name in names:
            self.assertTrue(s.is_bundle_name(name), name)
            stem = name[len('gold-'):-len('.json') - 65] if name.startswith('gold-') else None
            found.add('full' if stem == '' else 'hero' if stem and stem.startswith('hero-') else stem)
        self.assertEqual(found, kinds, 'a real render writes every category of file')

    # Name shapes, each with {sha} for a 64-hex digest. ELIGIBLE are names render_site writes; KEPT are not.
    ELIGIBLE = ['%s-{sha}.json' % rank for rank in s.base.BRACKETS] + \
               ['silver-%s-{sha}.json' % part for part in ('core',) + s.projection.PARTS] + \
               ['paragon-hero-the-fey-{sha}.json', 'bronze-hero-iggy-scorch-{sha}.json', 'master-hero-kaelen-{sha}.json']
    KEPT = ['notes-{sha}.json',                                         # an unrelated name in the checksum shape
            'gold---{sha}.json',                                        # an empty part
            'tin-{sha}.json', 'Gold-{sha}.json', 'grandmaster-core-{sha}.json',   # unsupported ranks
            'gold-misc-{sha}.json', 'gold-cores-{sha}.json', 'gold-hero-{sha}.json',  # malformed parts
            'gold-hero-The_Fey-{sha}.json', 'gold-hero-the fey-{sha}.json', 'gold-hero-the.fey-{sha}.json',  # malformed hero names
            'gold-hero---{sha}.json', 'gold-hero--fey-{sha}.json', 'gold-hero-fey--{sha}.json', 'gold-hero-the--fey-{sha}.json',  # empty words
            'gold-hero-the-fey-{sha}-{sha}.json', 'gold-hero-{sha}-{sha}.json',  # a digest as a slug word
            'gold-{short}.json', 'gold-{sha}0.json', 'gold-core-{upper}.json',  # wrong checksums
            'gold-{sha}.json.gz', 'gold-{sha}.js', 'gold-{sha}.JSON', 'gold-{sha}',  # wrong extensions
            'notes.json', 'README.txt', '.gitkeep']

    @staticmethod
    def fill(shape, sha):
        return shape.format(sha=sha, short=sha[:-1], upper=sha.upper())

    def test_the_name_rule_rejects_case_only_and_malformed_variants(self):
        # Parser only, no files: the same digest throughout, so case-only variants (Gold-, .JSON, an upper-case digest)
        # differ from an eligible name by case alone and must still be rejected.
        sha = 'ab' * 32
        for shape in self.ELIGIBLE: self.assertTrue(s.is_bundle_name(self.fill(shape, sha)), shape)
        for shape in self.KEPT: self.assertFalse(s.is_bundle_name(self.fill(shape, sha)), shape)

    def test_only_names_render_site_writes_are_ever_removed(self):
        manifest = self.render()
        # On disk every file gets its own digest: on a case-insensitive file system (Windows, macOS) gold-<sha>.json,
        # Gold-<sha>.json and gold-<sha>.JSON with one digest are the same file (VERIFY-3 on the owner PC).
        digest = lambda i: hashlib.sha256(b'preview-retention-fixture-%d' % i).hexdigest()
        eligible = [self.fill(shape, digest(i)) for i, shape in enumerate(self.ELIGIBLE)]
        kept = [self.fill(shape, digest(100 + i)) for i, shape in enumerate(self.KEPT)]
        for name in eligible: self.assertTrue(s.is_bundle_name(name), name)
        for name in kept: self.assertFalse(s.is_bundle_name(name), name)
        folder = self.out / 'bundles'
        before = {p.name.casefold() for p in folder.iterdir()}
        planted = eligible + kept
        self.assertEqual(len({n.casefold() for n in planted}), len(planted), 'fixture names are distinct under casefold')
        self.assertFalse(before & {n.casefold() for n in planted}, 'and distinct from what the render wrote')
        paths = {name: self.plant(name, 30) for name in planted}
        self.assertEqual(len(list(folder.iterdir())), len(before) + len(planted), 'every planted file exists as its own entry')
        result = s.prune_bundles(self.out, manifest)
        self.assertEqual(result['removed'], len(eligible))
        self.assertEqual(result['bytes'], 2 * len(eligible))
        for name in eligible: self.assertFalse(paths[name].exists(), name + ' is a superseded generated file')
        for name in kept: self.assertTrue(paths[name].exists(), name + ' is not a name render_site writes')
        self.assertEqual(len(list(folder.iterdir())), len(before) + len(kept))

    def inaccessible(self, **behaviours):
        """Plant one old blocked file and three old eligible ones of distinct sizes, list the blocked one first, and
        replace the named Path methods for the blocked file only. The other three must still go, with exact counts
        and bytes, and the blocked file must stay."""
        manifest = self.render()
        blocked = self.plant('gold-' + '1' * 64 + '.json', 30)
        others = [self.plant('gold-' + d * 64 + '.json', 30) for d in '234']
        for size, path in enumerate(others, 1):
            path.write_bytes(b'x' * (size * 100)); os.utime(path, (time.time() - 30 * DAY,) * 2)
        listing = Path.iterdir
        def ordered(path): return iter(sorted(listing(path), key=lambda p: p.name != blocked.name))
        def only_blocked(method, behaviour):
            original = getattr(Path, method)
            def patched(path, *a, **kw):
                return behaviour(path) if path.name == blocked.name else original(path, *a, **kw)
            return mock.patch.object(Path, method, patched)
        patches = [mock.patch.object(Path, 'iterdir', ordered)] + [only_blocked(m, b) for m, b in behaviours.items()]
        for patch in patches: patch.start()
        try:
            result = s.prune_bundles(self.out, manifest)
        finally:
            for patch in reversed(patches): patch.stop()
        self.assertEqual(result, {'removed': 3, 'bytes': 600})
        self.assertTrue(blocked.exists(), 'the file that could not be handled is left for the next render')
        for path in others: self.assertFalse(path.exists())

    @staticmethod
    def deny(path):
        raise PermissionError(13, 'Access is denied', str(path))

    def test_a_symlink_check_that_fails_skips_only_that_file(self):
        self.inaccessible(is_symlink=self.deny)

    def test_a_regular_file_check_that_fails_skips_only_that_file(self):
        self.inaccessible(is_file=self.deny)

    def test_a_metadata_read_that_fails_skips_only_that_file(self):
        # The two checks before it pass for the blocked file, so only its stat() fails.
        self.inaccessible(is_symlink=lambda p: False, is_file=lambda p: True, stat=self.deny)

    def test_a_removal_that_fails_skips_only_that_file(self):
        self.inaccessible(unlink=self.deny)

    def test_a_file_that_vanishes_before_removal_is_skipped(self):
        def vanish(path, original, *a, **kw):
            os.remove(path); raise FileNotFoundError(2, 'No such file', str(path))
        manifest = self.render()
        gone = self.plant('gold-' + '5' * 64 + '.json', 30)
        stay_named = next(iter(self.named(manifest)))
        original = Path.unlink
        def patched(path, *a, **kw):
            if path.name == gone.name: return vanish(path, original)
            return original(path, *a, **kw)
        with mock.patch.object(Path, 'unlink', patched):
            result = s.prune_bundles(self.out, manifest)
        self.assertEqual(result, {'removed': 0, 'bytes': 0}, 'a file someone else removed is not counted')
        self.assertTrue((self.out / 'bundles' / stay_named).is_file())


if __name__ == '__main__':
    unittest.main()
