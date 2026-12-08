"""版上げのスクリプトが、版の書かれたすべての場所をそろえて変え、失敗のときは何も変えないことを確認する。"""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import manifest
import validate

TOOLS = Path(__file__).resolve().parent
REPOSITORY = TOOLS.parents[1]
COPIED = ["tools/conformance/manifest.py", "docs/conformance-guide.md", "docs/conformance-guide.ja.md"]


class BumpVersionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="bump-test-", dir=TOOLS)
        self.repository = Path(self.temporary.name)
        shutil.copytree(REPOSITORY / "conformance", self.repository / "conformance")
        for relative in COPIED:
            (self.repository / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPOSITORY / relative, self.repository / relative)
        self.old = manifest.VERSION

    def tearDown(self):
        self.temporary.cleanup()

    def bump(self, *arguments):
        return subprocess.run([sys.executable, str(TOOLS / "bump_version.py"), *arguments,
                               "--repo-root", str(self.repository)], capture_output=True, text=True)

    def snapshot(self):
        return {path: path.read_bytes() for path in sorted(self.repository.rglob("*")) if path.is_file()}

    def test_bump_updates_every_version_and_rebuilds_the_manifest(self):
        result = self.bump("9.0.0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"bump: OK ({self.old} -> 9.0.0", result.stdout)
        verify = subprocess.run([sys.executable, str(self.repository / "tools/conformance/manifest.py"), "verify",
                                 "--root", str(self.repository / "conformance")], capture_output=True, text=True)
        self.assertEqual(verify.returncode, 0, verify.stderr)
        self.assertIn("version 9.0.0", verify.stdout)
        validate.validate(self.repository / "conformance", validate.DEFAULT_SPEC_ROOT, check_manifest=False)
        for path, content in self.snapshot().items():
            with self.subTest(path=path.relative_to(self.repository).as_posix()):
                self.assertNotIn(self.old.encode("utf-8"), content)

    def test_missing_place_fails_without_changing_any_file(self):
        guide = self.repository / "docs/conformance-guide.md"
        guide.write_text(guide.read_text(encoding="utf-8").replace(f"The version of the data is `{self.old}`.", ""),
                         encoding="utf-8")
        before = self.snapshot()
        result = self.bump("9.0.0")
        self.assertEqual(result.returncode, 1)
        self.assertIn("bump: FAILED: docs/conformance-guide.md: 置き換える文字列が 1 つではない（0 個）", result.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_same_or_malformed_version_is_rejected(self):
        before = self.snapshot()
        for version in [self.old, "9.0", "v9.0.0"]:
            with self.subTest(version=version):
                result = self.bump(version)
                self.assertEqual(result.returncode, 1)
                self.assertIn("bump: FAILED:", result.stderr)
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
