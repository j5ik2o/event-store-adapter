#!/usr/bin/env python3
"""適合データの版を、版が書かれたすべての場所でそろえて上げ、manifest を作り直す。"""

import argparse
import hashlib
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

DEFAULT_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
VERSION_PATTERN = re.compile(r'^VERSION = "([^"]+)"$', re.M)
PLANS = ("docs/plan/implementation-plan.md", "docs/plan/implementation-plan.ja.md")


def current_version(repository_root):
    text = (repository_root / "tools/conformance/manifest.py").read_text(
        encoding="utf-8"
    )
    found = VERSION_PATTERN.findall(text)
    if len(found) != 1:
        raise ValueError(
            f"tools/conformance/manifest.py: VERSION の行が 1 つではない（{len(found)} 個）"
        )
    return found[0]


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


def bump(repository_root, new, placed_on):
    old = current_version(repository_root)
    if not re.fullmatch(r"\d+\.\d+\.\d+", new):
        raise ValueError(f"版の形が MAJOR.MINOR.PATCH ではない: {new}")
    if new == old:
        raise ValueError(f"版が今と同じ: {new}")
    date.fromisoformat(placed_on)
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
    for relative, pattern, replacement in dated_replacements(old, new, placed_on):
        contents[relative] = substitute(relative, read(relative), pattern, replacement)
    # 実装計画は manifest の対象の外なので、manifest を作り直した後に書く。置き換える場所があることは書く前に確かめる。
    for relative, pattern, replacement in hash_replacements(old, new, "0" * 64):
        substitute(relative, read(relative), pattern, replacement)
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
    args = parser.parse_args()
    try:
        old, files, digest = bump(args.repo_root, args.version, args.date)
        print(f"bump: OK ({old} -> {args.version}, {files} files, manifest rebuilt)")
        print(f"manifest sha256: {digest}")
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"bump: FAILED: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
