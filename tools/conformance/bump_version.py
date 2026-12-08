#!/usr/bin/env python3
"""適合データの版と文書件数を一括更新し、manifest を作り直して自己検証する。"""

import argparse
import hashlib
import importlib.util
import re
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

from documents import (
    DOCUMENT_COUNTS,
    collect_facts,
    read_manifest_version,
    sync_document_counts,
)

DEFAULT_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
PLANS = ("docs/plan/implementation-plan.md", "docs/plan/implementation-plan.ja.md")


def resolve_spec_root(repository_root, spec_root=None):
    if spec_root is not None:
        return spec_root
    candidate = repository_root / "docs" / "spec"
    if (candidate / "core-contract.md").is_file():
        return candidate
    return DEFAULT_REPOSITORY_ROOT / "docs" / "spec"


def replacements(repository_root, old, new):
    """(リポジトリのルートからの相対パス, 置き換える前, 置き換えた後) の一覧。各組は各ファイルにちょうど 1 回ある。"""
    data = repository_root / "conformance"
    result = [
        ("tools/conformance/manifest.py", f'VERSION = "{old}"', f'VERSION = "{new}"'),
        (
            "conformance/README.md",
            f"データの版は `{old}` である。",
            f"データの版は `{new}` である。",
        ),
        (
            "docs/conformance-guide.ja.md",
            f"データの版は `{old}` である。",
            f"データの版は `{new}` である。",
        ),
        (
            "docs/conformance-guide.ja.md",
            f"配布物の版（`{old}`）",
            f"配布物の版（`{new}`）",
        ),
        (
            "docs/conformance-guide.md",
            f"The version of the data is `{old}`.",
            f"The version of the data is `{new}`.",
        ),
        (
            "docs/conformance-guide.md",
            f"pinned to the version of the distribution (`{old}`)",
            f"pinned to the version of the distribution (`{new}`)",
        ),
    ]
    for path in sorted(data.rglob("*.json")):
        relative = path.relative_to(repository_root).as_posix()
        if path.parent == data / "schema":
            if path.name != "common.schema.json":
                result.append((relative, f'"const": "{old}"', f'"const": "{new}"'))
        elif path != data / "manifest.json":
            result.append((relative, f'"version": "{old}"', f'"version": "{new}"'))
    return result


def dated_replacements(old, new, placed_on):
    """仕様の README の表の行。前の版の日付は、今の行から読む。"""
    return [
        (
            "docs/spec/README.md",
            re.compile(rf"\(v{re.escape(old)}, (\d{{4}}-\d{{2}}-\d{{2}}); "),
            rf"(v{new}, {placed_on}; v{old} is \1, ",
        ),
        (
            "docs/spec/README.ja.md",
            re.compile(rf"（v{re.escape(old)}、(\d{{4}}-\d{{2}}-\d{{2}})。"),
            rf"（v{new}、{placed_on}。v{old} は \1、",
        ),
    ]


def hash_replacements(old, new, digest):
    """実装計画の manifest の SHA-256 の並び。manifest を作り直した後でだけ値が決まる。"""
    return [
        (
            PLANS[0],
            re.compile(rf"v{re.escape(old)} is `([0-9a-f]{{64}})`\)"),
            rf"v{old} is `\1`, v{new} is `{digest}`)",
        ),
        (
            PLANS[1],
            re.compile(rf"v{re.escape(old)} は `([0-9a-f]{{64}})`）"),
            rf"v{old} は `\1`、v{new} は `{digest}`）",
        ),
    ]


def substitute(relative, text, pattern, replacement):
    updated, found = pattern.subn(replacement, text)
    if found != 1:
        raise ValueError(
            f"{relative}: 置き換える文字列が 1 つではない（{found} 個）: {pattern.pattern}"
        )
    return updated


def _prepare_contents(repository_root, old, new, placed_on, facts):
    contents = {}

    def read(relative):
        if relative not in contents:
            contents[relative] = (
                (repository_root / relative).read_bytes().decode("utf-8")
            )
        return contents[relative]

    for relative, before, after in replacements(repository_root, old, new):
        found = read(relative).count(before)
        if found != 1:
            raise ValueError(
                f"{relative}: 置き換える文字列が 1 つではない（{found} 個）: {before}"
            )
        contents[relative] = contents[relative].replace(before, after)
    for relative in DOCUMENT_COUNTS:
        contents[relative] = sync_document_counts(relative, read(relative), facts)
    for relative, pattern, replacement in dated_replacements(old, new, placed_on):
        contents[relative] = substitute(relative, read(relative), pattern, replacement)
    # 実装計画は manifest の対象の外なので、manifest を作り直した後に書く。置き換える場所があることは書く前に確かめる。
    for relative, pattern, replacement in hash_replacements(old, new, "0" * 64):
        substitute(relative, read(relative), pattern, replacement)
    return contents


def _validate_command(repository_root, spec_root):
    tools_dir = Path(__file__).resolve().parent
    args = [
        str(tools_dir / "validate.py"),
        "--root",
        str(repository_root / "conformance"),
        "--spec-root",
        str(spec_root),
        "--document-root",
        str(repository_root),
    ]
    if importlib.util.find_spec("jsonschema") is not None:
        return [sys.executable, *args]
    uv = shutil.which("uv")
    if uv is not None:
        return [
            uv,
            "run",
            "--project",
            str(tools_dir),
            "--locked",
            "python",
            *args,
        ]
    return [sys.executable, *args]


def _verify_repository(repository_root, spec_root):
    subprocess.run(
        [
            sys.executable,
            str(repository_root / "tools/conformance/manifest.py"),
            "verify",
            "--root",
            str(repository_root / "conformance"),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    subprocess.run(
        _validate_command(repository_root, spec_root),
        check=True,
        stdout=subprocess.DEVNULL,
    )


def bump(repository_root, new, placed_on, spec_root=None, dry_run=False):
    old = read_manifest_version(repository_root)
    if not re.fullmatch(r"\d+\.\d+\.\d+", new):
        raise ValueError(f"版の形が MAJOR.MINOR.PATCH ではない: {new}")
    if new == old:
        raise ValueError(f"版が今と同じ: {new}")
    date.fromisoformat(placed_on)
    resolved_spec_root = resolve_spec_root(repository_root, spec_root)
    facts = collect_facts(repository_root / "conformance", resolved_spec_root)
    contents = _prepare_contents(repository_root, old, new, placed_on, facts)
    if dry_run:
        return old, len(contents), None
    for relative, text in contents.items():
        if relative not in PLANS:
            (repository_root / relative).write_bytes(text.encode("utf-8"))
    subprocess.run(
        [
            sys.executable,
            str(repository_root / "tools/conformance/manifest.py"),
            "rebuild",
            "--root",
            str(repository_root / "conformance"),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    digest = hashlib.sha256(
        (repository_root / "conformance/manifest.json").read_bytes()
    ).hexdigest()
    for relative, pattern, replacement in hash_replacements(old, new, digest):
        text = substitute(relative, contents[relative], pattern, replacement)
        (repository_root / relative).write_bytes(text.encode("utf-8"))
    _verify_repository(repository_root, resolved_spec_root)
    return old, len(contents), digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", help="新しい版（MAJOR.MINOR.PATCH）")
    parser.add_argument(
        "--date",
        required=True,
        help="版を置く日（YYYY-MM-DD）。仕様の README の表に書く",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=DEFAULT_REPOSITORY_ROOT,
        help="リポジトリのルート（試験で写しを使うとき）",
    )
    parser.add_argument(
        "--spec-root",
        type=Path,
        default=None,
        help="仕様文書があるディレクトリ（未指定時は <repo-root>/docs/spec）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="ファイルを書き換えずに置換対象と件数同期の整合だけを確かめる",
    )
    args = parser.parse_args()
    try:
        old, files, digest = bump(
            args.repo_root,
            args.version,
            args.date,
            spec_root=args.spec_root,
            dry_run=args.dry_run,
        )
        if args.dry_run:
            print(
                f"bump: DRY-RUN ({old} -> {args.version}, {files} files would be updated)"
            )
        else:
            print(
                f"bump: OK ({old} -> {args.version}, {files} files, manifest rebuilt, verified)"
            )
            print(f"manifest sha256: {digest}")
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"bump: FAILED: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
