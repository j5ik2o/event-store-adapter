#!/usr/bin/env python3
"""適合データの版を、版が書かれたすべての場所でそろえて上げ、manifest を作り直す。"""

import argparse
from pathlib import Path
import re
import subprocess
import sys

DEFAULT_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
VERSION_PATTERN = re.compile(r'^VERSION = "([^"]+)"$', re.M)


def current_version(repository_root):
    text = (repository_root / "tools/conformance/manifest.py").read_text(encoding="utf-8")
    found = VERSION_PATTERN.findall(text)
    if len(found) != 1:
        raise ValueError(f"tools/conformance/manifest.py: VERSION の行が 1 つではない（{len(found)} 個）")
    return found[0]


def replacements(repository_root, old, new):
    """(リポジトリのルートからの相対パス, 置き換える前, 置き換えた後) の一覧。各組は各ファイルにちょうど 1 回ある。"""
    data = repository_root / "conformance"
    result = [("tools/conformance/manifest.py", f'VERSION = "{old}"', f'VERSION = "{new}"'),
              ("conformance/README.md", f"データの版は `{old}` である。", f"データの版は `{new}` である。"),
              ("docs/conformance-guide.ja.md", f"データの版は `{old}` である。", f"データの版は `{new}` である。"),
              ("docs/conformance-guide.ja.md", f"配布物の版（`{old}`）", f"配布物の版（`{new}`）"),
              ("docs/conformance-guide.md", f"The version of the data is `{old}`.", f"The version of the data is `{new}`."),
              ("docs/conformance-guide.md", f"pinned to the version of the distribution (`{old}`)",
               f"pinned to the version of the distribution (`{new}`)")]
    for path in sorted(data.rglob("*.json")):
        relative = path.relative_to(repository_root).as_posix()
        if path.parent == data / "schema":
            if path.name != "common.schema.json":
                result.append((relative, f'"const": "{old}"', f'"const": "{new}"'))
        elif path != data / "manifest.json":
            result.append((relative, f'"version": "{old}"', f'"version": "{new}"'))
    return result


def bump(repository_root, new):
    old = current_version(repository_root)
    if not re.fullmatch(r"\d+\.\d+\.\d+", new):
        raise ValueError(f"版の形が MAJOR.MINOR.PATCH ではない: {new}")
    if new == old:
        raise ValueError(f"版が今と同じ: {new}")
    contents = {}
    for relative, before, after in replacements(repository_root, old, new):
        if relative not in contents:
            contents[relative] = (repository_root / relative).read_bytes().decode("utf-8")
        found = contents[relative].count(before)
        if found != 1:
            raise ValueError(f"{relative}: 置き換える文字列が 1 つではない（{found} 個）: {before}")
        contents[relative] = contents[relative].replace(before, after)
    for relative, text in contents.items():
        (repository_root / relative).write_bytes(text.encode("utf-8"))
    subprocess.run([sys.executable, str(repository_root / "tools/conformance/manifest.py"), "rebuild",
                    "--root", str(repository_root / "conformance")], check=True, stdout=subprocess.DEVNULL)
    return old, len(contents)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", help="新しい版（MAJOR.MINOR.PATCH）")
    parser.add_argument("--repo-root", type=Path, default=DEFAULT_REPOSITORY_ROOT,
                        help="リポジトリのルート（試験で写しを使うとき）")
    args = parser.parse_args()
    try:
        old, files = bump(args.repo_root, args.version)
        print(f"bump: OK ({old} -> {args.version}, {files} files, manifest rebuilt)")
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"bump: FAILED: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
