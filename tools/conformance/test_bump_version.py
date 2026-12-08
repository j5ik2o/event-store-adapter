"""版上げのスクリプトが、版と文書件数をそろえて更新・自己検証し、失敗や dry-run のときは何も変えないことを確認する。"""

import hashlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import manifest
import validate

TOOLS = Path(__file__).resolve().parent
REPOSITORY = TOOLS.parents[1]
COPIED = [
    "tools/conformance/manifest.py",
    "docs/conformance-guide.md",
    "docs/conformance-guide.ja.md",
    "docs/spec/README.md",
    "docs/spec/README.ja.md",
    "docs/plan/implementation-plan.md",
    "docs/plan/implementation-plan.ja.md",
]
# 過去の版を記録として残す文書。古い版の番号が残ってよい。
HISTORY = {
    "docs/spec/README.md",
    "docs/spec/README.ja.md",
    "docs/plan/implementation-plan.md",
    "docs/plan/implementation-plan.ja.md",
}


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
        return subprocess.run(
            [
                sys.executable,
                str(TOOLS / "bump_version.py"),
                *arguments,
                "--repo-root",
                str(self.repository),
            ],
            capture_output=True,
            text=True,
        )

    def snapshot(self):
        return {
            path: path.read_bytes()
            for path in sorted(self.repository.rglob("*"))
            if path.is_file()
        }

    def text(self, relative):
        return (self.repository / relative).read_text(encoding="utf-8")

    def test_bump_updates_every_version_and_rebuilds_the_manifest(self):
        result = self.bump("9.0.0", "--date", "2099-01-02")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"bump: OK ({self.old} -> 9.0.0", result.stdout)
        self.assertIn("verified", result.stdout)
        verify = subprocess.run(
            [
                sys.executable,
                str(self.repository / "tools/conformance/manifest.py"),
                "verify",
                "--root",
                str(self.repository / "conformance"),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(verify.returncode, 0, verify.stderr)
        self.assertIn("version 9.0.0", verify.stdout)
        validate.validate(
            self.repository / "conformance",
            validate.DEFAULT_SPEC_ROOT,
            check_manifest=True,
            document_root=self.repository,
        )
        for path, content in self.snapshot().items():
            relative = path.relative_to(self.repository).as_posix()
            if relative not in HISTORY:
                with self.subTest(path=relative):
                    self.assertNotIn(self.old.encode("utf-8"), content)

    def test_bump_adds_the_version_to_the_specification_table_and_the_plan_hashes(self):
        result = self.bump("9.0.0", "--date", "2099-01-02")
        self.assertEqual(result.returncode, 0, result.stderr)
        digest = hashlib.sha256(
            (self.repository / "conformance/manifest.json").read_bytes()
        ).hexdigest()
        self.assertIn(f"manifest sha256: {digest}", result.stdout)
        self.assertRegex(
            self.text("docs/spec/README.md"),
            rf"\(v9\.0\.0, 2099-01-02; v{self.old} is \d{{4}}-\d{{2}}-\d{{2}}, ",
        )
        self.assertRegex(
            self.text("docs/spec/README.ja.md"),
            rf"（v9\.0\.0、2099-01-02。v{self.old} は \d{{4}}-\d{{2}}-\d{{2}}、",
        )
        self.assertRegex(
            self.text("docs/plan/implementation-plan.md"),
            rf"v{self.old} is `[0-9a-f]{{64}}`, v9\.0\.0 is `{digest}`\)",
        )
        self.assertRegex(
            self.text("docs/plan/implementation-plan.ja.md"),
            rf"v{self.old} は `[0-9a-f]{{64}}`、v9\.0\.0 は `{digest}`）",
        )

    def test_dry_run_validates_without_changing_any_file(self):
        before = self.snapshot()
        result = self.bump("9.0.0", "--date", "2099-01-02", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"bump: DRY-RUN ({self.old} -> 9.0.0", result.stdout)
        self.assertEqual(self.snapshot(), before)

    def test_bump_syncs_drifted_document_counts_before_manifest_and_verification(self):
        for relative, before, drifted in [
            ("conformance/README.md", "計173件で、", "計999件で、"),
            ("docs/conformance-guide.ja.md", "定義する127規則", "定義する999規則"),
            (
                "docs/conformance-guide.md",
                "It has 173 cases in total:",
                "It has 999 cases in total:",
            ),
        ]:
            path = self.repository / relative
            path.write_text(
                path.read_text(encoding="utf-8").replace(before, drifted, 1),
                encoding="utf-8",
            )
        with self.assertRaisesRegex(ValueError, "文書の数が実数と違う"):
            validate.validate(
                self.repository / "conformance",
                validate.DEFAULT_SPEC_ROOT,
                check_manifest=False,
                document_root=self.repository,
            )
        result = self.bump("9.0.0", "--date", "2099-01-02")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("計173件で、", self.text("conformance/README.md"))
        self.assertIn("定義する127規則", self.text("docs/conformance-guide.ja.md"))
        self.assertIn("It has 173 cases in total:", self.text("docs/conformance-guide.md"))
        validate.validate(
            self.repository / "conformance",
            validate.DEFAULT_SPEC_ROOT,
            check_manifest=True,
            document_root=self.repository,
        )

    def test_self_verification_fails_when_coverage_is_stale(self):
        (self.repository / "conformance/COVERAGE.md").write_text(
            "stale coverage\n", encoding="utf-8"
        )
        result = self.bump("9.0.0", "--date", "2099-01-02")
        self.assertEqual(result.returncode, 1)
        self.assertIn("bump: FAILED:", result.stderr)

    def test_missing_place_fails_without_changing_any_file(self):
        for relative, before in [
            ("docs/conformance-guide.md", f"The version of the data is `{self.old}`."),
            ("docs/plan/implementation-plan.ja.md", f"v{self.old} は `"),
        ]:
            with self.subTest(path=relative):
                original = self.text(relative)
                (self.repository / relative).write_text(
                    original.replace(before, ""), encoding="utf-8"
                )
                snapshot = self.snapshot()
                result = self.bump("9.0.0", "--date", "2099-01-02")
                self.assertEqual(result.returncode, 1)
                self.assertIn(
                    f"bump: FAILED: {relative}: 置き換える文字列が 1 つではない（0 個）",
                    result.stderr,
                )
                self.assertEqual(self.snapshot(), snapshot)
                (self.repository / relative).write_text(original, encoding="utf-8")

    def test_same_or_malformed_version_or_date_is_rejected(self):
        before = self.snapshot()
        for arguments in [
            [self.old, "--date", "2099-01-02"],
            ["9.0", "--date", "2099-01-02"],
            ["v9.0.0", "--date", "2099-01-02"],
            ["9.0.0", "--date", "2099-13-01"],
        ]:
            with self.subTest(arguments=arguments):
                result = self.bump(*arguments)
                self.assertEqual(result.returncode, 1)
                self.assertIn("bump: FAILED:", result.stderr)
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
