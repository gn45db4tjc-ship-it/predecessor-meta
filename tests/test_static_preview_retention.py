"""Superseded preview bundles are pruned (Dec 2026).

The Windows collector renders into the same .local-publisher/preview folder every three hours and
render_site never removed a checksum-named file, so about 39,000 superseded files (21 GB) piled up.
render_site now removes a file the new manifest does not name once it is BUNDLE_KEEP_DAYS old. A
named file, a recent one, a file with another name and a directory are never removed."""
import copy, os, tempfile, time, unittest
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

    def test_the_name_pattern_matches_what_render_site_writes(self):
        manifest = self.render()
        for name in self.named(manifest):
            self.assertRegex(name, s.BUNDLE_NAME)


if __name__ == '__main__':
    unittest.main()
