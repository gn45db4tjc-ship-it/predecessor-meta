"""Superseded preview bundles are pruned (Dec 2026).

The Windows collector renders into the same .local-publisher/preview folder every three hours and
render_site never removed a checksum-named file, so about 39,000 superseded files (21 GB) piled up.
render_site now removes a file the new manifest does not name once it is BUNDLE_KEEP_DAYS old. A
named file, a recent one, a file with another name, a symlink and a directory are never removed."""
import copy, os, tempfile, time, unittest
from unittest import mock
from pathlib import Path

import static_publish as s
from test_static_publish import bundle, official

DAY = 86400


class PreviewRetention(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.state, self.out = root / 'state', root / 'site'
        s.retain_success(copy.deepcopy(bundle()), self.state)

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
        manifest = s.render_site(empty, self.out, {'patch_check': s.patch_summary(official())})
        self.assertFalse(any(c['status'] == 'available' for c in manifest['cohorts'].values()))
        self.assertTrue(old.exists(), 'with nothing to publish the previous files stay')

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

    def test_the_name_pattern_matches_what_render_site_writes(self):
        manifest = self.render()
        for name in self.named(manifest):
            self.assertRegex(name, s.BUNDLE_NAME)


if __name__ == '__main__':
    unittest.main()
