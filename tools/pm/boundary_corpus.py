#!/usr/bin/env python3
"""Run the four PM CLI boundary contracts offline. See boundary_corpus.md."""

import argparse
import hashlib
import json
import os
import platform
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

from boundary_corpus_checks import (
    check as check,
)
from boundary_corpus_checks import (
    retention as retention,
)
from boundary_corpus_checks import (
    run_case as _run_case,
)
from boundary_corpus_checks import (
    save,
)

TARGETS = ("pr_file_diff", "repository_coverage", "artifact_evidence", "ci_status")
RECIPES = {
    "pr_file_diff": ("normal", "invalid_marker", "huge_hunk_integer"),
    "repository_coverage": ("integer", "bool", "float", "deep", "acquisition_error"),
    "artifact_evidence": (
        "roundtrip",
        "absolute_path",
        "json_escape",
        "invalid_contract",
    ),
    "ci_status": ("replay",),
}
FAKE_GH = (
    "import json, pathlib, sys\n"
    "p, args = pathlib.Path(__file__).parent, sys.argv[1:]\n"
    "if args[:1] != ['api'] or '--method' not in args or args[args.index('--method') + 1] != 'GET':\n"
    "    sys.exit(91)\n"
    "with (p / 'calls.jsonl').open('a') as f:\n"
    "    f.write(json.dumps(args) + '\\n')\n"
    "n = len((p / 'calls.jsonl').read_text(encoding='utf-8').splitlines())\n"
    "responses = json.loads((p / 'responses.json').read_text(encoding='utf-8'))\n"
    "if n > len(responses):\n"
    "    sys.exit(92)\n"
    "print(json.dumps(responses[n - 1]))\n"
)


class Unsupported(Exception):
    pass


def _prepare_pr_diff(recipe, directory, python, env, output):
    meta = {
        "head": {"sha": "1" * 40},
        "base": {"sha": "2" * 40},
        "changed_files": 1,
        "additions": 1,
        "deletions": 1,
    }
    patch = "@@ -1 +1 @@\n-a\n+b"
    if recipe == "invalid_marker":
        patch = "@@ -1 +1 @@\n\\ No newline at end of file\n-a\n+b"
    elif recipe == "huge_hunk_integer":
        patch = "@@ -" + "9" * 5000 + " +1 @@\n-a\n+b"
    row = {
        "filename": "x",
        "status": "modified",
        "sha": "3" * 40,
        "additions": 1,
        "deletions": 1,
        "changes": 2,
        "patch": patch,
    }
    save(directory / "responses.json", [meta, [row], meta])
    driver = directory / "fake-gh.py"
    driver.write_text(FAKE_GH, encoding="utf-8")
    fake = directory / "gh"
    fake.write_text(
        f'#!/bin/sh\nexec {shlex.quote(python)} -B {shlex.quote(str(driver))} "$@"\n',
        encoding="utf-8",
    )
    fake.chmod(0o700)
    env["PATH"] = str(directory)
    return ["owner/repo", "1", "--file", "x"], env, output


def _prepare_repo_coverage(recipe, directory, env, output):
    version = True if recipe == "bool" else 1.0 if recipe == "float" else 1
    ledger = {
        "schema_version": version,
        "sources": {
            "fixture": {"url": "https://example.invalid", "scope": "synthetic"}
        },
        "repositories": [{"repo": "j5ik2o/example", "sources": ["fixture"]}],
    }
    results = (
        [{"repo": "example", "error": "recorded acquisition failure"}]
        if recipe == "acquisition_error"
        else [
            {
                "repo": "example",
                "prs": 0,
                "issues": 0,
                "milestones": [],
                "pagination": [],
            }
        ]
    )
    save(directory / "ledger.json", ledger)
    save(directory / "input.json", {"at": "2026-11-10T00:00:00Z", "results": results})
    empty_conn = {"nodes": [], "pageInfo": {"hasNextPage": False}}
    raw = {
        "data": {
            "repository": {
                "name": "example",
                "pullRequests": empty_conn,
                "issues": empty_conn,
                "milestones": empty_conn,
            }
        }
    }
    save(directory / "example.json", raw)
    if recipe == "deep":
        payload = json.dumps(raw).replace(
            '"name": "example"',
            '"name": "example", "extra": ' + "[" * 1100 + "0" + "]" * 1100,
        )
        (directory / "example.json").write_text(payload, encoding="utf-8")
    args = [
        "--ledger",
        str(directory / "ledger.json"),
        "--inventory",
        str(directory / "input.json"),
        "--records-dir",
        str(directory),
    ]
    return args, env, output


def _prepare_artifact_evidence(case, recipe, directory, env):
    root = directory
    if case.get("long_path"):
        if not hasattr(os, "pathconf") or os.pathconf(directory, "PC_PATH_MAX") < 3500:
            raise Unsupported(
                "long Unicode path requires PATH_MAX >=3500; Linux case unexecuted"
            )
        levels = 14 if recipe == "absolute_path" else 10
        expanded = directory.joinpath(*(["あ" * 75] * levels))
        if recipe == "json_escape" and len(str(expanded / "f255.txt")) > 1024:
            raise Unsupported(
                "JSON byte limit fixture cannot be isolated within the 1024-character path limit"
            )
        try:
            for _ in range(levels):
                root = root / ("あ" * 75)
                root.mkdir()
        except OSError as exc:
            raise Unsupported("fixture path could not be created: " + str(exc)) from exc
    roles = ("script", "raw", "log", "report")
    count = 256 if recipe == "json_escape" else 4
    suffix = 'é"\\.txt' if recipe == "roundtrip" else ".txt"
    rows = [{"path": f"f{i}{suffix}", "role": roles[i % 4]} for i in range(count)]
    for row in rows:
        (root / row["path"]).write_text("fixture\n", encoding="utf-8")
    spec = {
        "task_id": "boundary",
        "artifact_root": ".",
        "first_artifact": rows[0]["path"],
        "deadline": "2026-01-01T00:00:00Z",
        "required_files": rows[:1] if recipe == "invalid_contract" else rows,
    }
    save(root / "contract.json", spec)
    output = root / "manifest.json"
    return (
        ["generate", str(root / "contract.json"), "--output", str(output)],
        env,
        output,
    )


def prepare(case, directory, python):
    """Create only named local recipes; corpus data contains no command templates."""
    target, recipe = case["target"], case["recipe"]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GH_", "GITHUB_"))}
    env.update(HOME=str(directory), TMPDIR=str(directory), PYTHONDONTWRITEBYTECODE="1")
    output = directory / "manifest.json"
    if target == "ci_status":
        save(directory / "input.json", case["fixture"])
        return ["--replay", str(directory / "input.json")], env, output
    if target == "pr_file_diff":
        return _prepare_pr_diff(recipe, directory, python, env, output)
    if target == "repository_coverage":
        return _prepare_repo_coverage(recipe, directory, env, output)
    return _prepare_artifact_evidence(case, recipe, directory, env)


def run_case(case, directory, python, script, historical=False):
    return _run_case(prepare, case, directory, python, script, historical=historical)


def _execute_case(case, root, historical_dir):
    if case["target"] not in TARGETS or case["recipe"] not in RECIPES[case["target"]]:
        return {
            "case": case["id"],
            "state": "incomplete",
            "error": "unsupported recipe",
        }
    directory = root / case["id"]
    directory.mkdir()
    script = Path(__file__).with_name(case["target"] + ".py").resolve()
    entry = {"case": case["id"], "state": "incomplete"}
    try:
        entry["source_sha256"] = hashlib.sha256(script.read_bytes()).hexdigest()
        failures = run_case(case, directory, sys.executable, script)
        entry.update(state="fail" if failures else "pass", failures=failures)
        if historical_dir and not failures:
            old = historical_dir.resolve() / case["old_sha"] / (case["target"] + ".py")
            old_dir = directory / "historical"
            old_dir.mkdir()
            entry["old_sha256"] = hashlib.sha256(old.read_bytes()).hexdigest()
            failures = run_case(case, old_dir, sys.executable, old, historical=True)
            entry.update(
                state="fail" if failures else "pass",
                historical_failures=failures,
                historical="legal_control"
                if case.get("control")
                else "regression_signature",
            )
    except Unsupported as exc:
        entry.update(state="unsupported", error=str(exc))
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        entry.update(state="incomplete", error=type(exc).__name__ + ": " + str(exc))
    return entry


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, help="New evidence directory; never overwrites"
    )
    parser.add_argument(
        "--case", action="append", dest="ids", help="Select exact case ID; repeatable"
    )
    parser.add_argument(
        "--historical-dir",
        type=Path,
        help="Explicit trusted source directory: SHA/target.py",
    )
    args = parser.parse_args()
    root = (
        args.output or Path(tempfile.mkdtemp(prefix="pm-boundary-corpus-")) / "run"
    ).resolve()
    if root.exists():
        parser.error("--output must name a new directory")
    root.mkdir(parents=True, exist_ok=False)
    cases = json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))[
        "cases"
    ]
    ids = [c["id"] for c in cases]
    invalid_ids = (
        len(set(ids)) != len(ids)
        or any(not re.fullmatch(r"[a-z][a-z0-9_-]*", i) for i in ids)
        or any(not re.fullmatch(r"[0-9a-f]{40}", c["old_sha"]) for c in cases)
        or bool(args.ids and set(args.ids) - set(ids))
    )
    if invalid_ids:
        save(
            root / "results.json",
            {"state": "incomplete", "error": "duplicate or unknown case IDs"},
        )
        return 2
    selected = [c for c in cases if args.ids is None or c["id"] in args.ids]
    results = [_execute_case(case, root, args.historical_dir) for case in selected]
    state = (
        "incomplete"
        if not results
        or any(r["state"] in ("incomplete", "unsupported") for r in results)
        else "fail"
        if any(r["state"] == "fail" for r in results)
        else "pass"
    )
    summary = {
        "state": state,
        "python": sys.version,
        "platform": platform.platform(),
        "cases": results,
        "scope": list(TARGETS),
        "selected_cases": [c["id"] for c in selected],
        "full_corpus": len(selected) == len(cases),
        "external_GET": False,
        "CI_enforcement": False,
    }
    save(root / "results.json", summary)
    manifest = {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in root.rglob("*")
        if p.is_file()
    }
    save(root / "manifest.json", manifest)
    print(json.dumps({"state": state, "results": str(root / "results.json")}))
    return 0 if state == "pass" else 1 if state == "fail" else 2


if __name__ == "__main__":
    sys.exit(main())
