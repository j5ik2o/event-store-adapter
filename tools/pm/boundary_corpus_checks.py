"""Execution and assertion helpers for boundary_corpus.py."""

import json
import subprocess


def save(path, value):
    path.write_text(
        json.dumps(value, indent=2, ensure_ascii=True) + "\n", encoding="utf-8"
    )


def invoke(python, script, args, directory, env, label):
    command = [python, "-B", str(script)] + args
    proc = subprocess.run(
        command, cwd=directory, env=env, capture_output=True, timeout=60
    )
    (directory / (label + ".stdout")).write_bytes(proc.stdout)
    (directory / (label + ".stderr")).write_bytes(proc.stderr)
    result = {
        "command": command,
        "exit": proc.returncode,
        "stdout": proc.stdout.decode("utf-8"),
        "stderr": proc.stderr.decode("utf-8"),
    }
    save(directory / (label + ".json"), result)
    return result


def check(result, expected, output):
    problems = []
    if result["exit"] != expected["exit"]:
        problems.append(
            "exit: expected %s, got %s" % (expected["exit"], result["exit"])
        )
    try:
        report = json.loads(result["stdout"])
    except (ValueError, RecursionError):
        return problems + ["stdout is not one JSON value"]
    if not isinstance(report, dict):
        return problems + ["stdout is not a JSON object"]
    for pointer, value in expected.get("fields", {}).items():
        actual = report
        try:
            for key in pointer.split("/"):
                actual = actual[int(key)] if isinstance(actual, list) else actual[key]
            if type(actual) is not type(value) or actual != value:
                problems.append(f"{pointer}: expected {value!r}, got {actual!r}")
        except (KeyError, IndexError, TypeError, ValueError):
            problems.append(pointer + ": missing")
    for key, fragment in expected.get("contains", {}).items():
        if not isinstance(report.get(key), str) or fragment not in report[key]:
            problems.append(key + ": expected diagnostic fragment " + fragment)
    if bool(result["stderr"]) != (expected["stderr"] == "nonempty"):
        problems.append("stderr presence differs")
    if "Traceback" in result["stderr"]:
        problems.append("unexpected traceback")
    if output.exists() != expected["output"]:
        problems.append("output creation differs")
    if (
        "errors" in expected
        and bool(report.get("acquisition_errors")) != expected["errors"]
    ):
        problems.append("acquisition_errors presence differs")
    return problems


def retention(result, fixture):
    try:
        report = json.loads(result["stdout"])
    except (ValueError, RecursionError):
        return ["retention: stdout is not one JSON value"]
    if not isinstance(report, dict) or not isinstance(report.get("counts"), dict):
        return ["retention: missing report object or counts"]
    arrays = {
        "check_runs": "check_runs",
        "suites": "check_suites",
        "workflow_runs": "workflow_runs",
        "jobs": "jobs",
        "commit_statuses": "statuses",
    }
    problems = []
    for name, source in arrays.items():
        rows = [
            row
            for response in fixture["responses"].values()
            if isinstance(response.get("body"), dict)
            for row in response["body"].get(source, [])
        ]
        actual, count = report.get(name, []), report["counts"].get(name)
        if (
            not isinstance(actual, list)
            or type(count) is not int
            or count != len(rows)
            or len(actual) != len(rows)
        ):
            problems.append(name + ": lost rows or counts")
            continue
        for original, observed in zip(rows, actual):
            if not isinstance(observed, dict):
                problems.append(name + ": raw observation is not an object")
                continue
            if any(
                k not in observed
                or json.dumps(observed[k], sort_keys=True)
                != json.dumps(v, sort_keys=True)
                for k, v in original.items()
            ):
                problems.append(name + ": raw observation changed")
    return problems


def accepts_historical_integer(python, directory, env):
    probe = directory / "integer-probe.py"
    probe.write_text(
        "import json\ntry:\n    int('9' * 5000)\nexcept ValueError:\n"
        "    accepts = False\nelse:\n    accepts = True\n"
        "print(json.dumps({'accepts': accepts}))\n",
        encoding="utf-8",
    )
    result = invoke(python, probe, [], directory, env, "integer-probe")
    report = json.loads(result["stdout"])
    if (
        result["exit"] != 0
        or result["stderr"]
        or not isinstance(report, dict)
        or type(report.get("accepts")) is not bool
    ):
        raise ValueError("historical integer capability probe failed")
    return report["accepts"]


def run_case(prepare, case, directory, python, script, historical=False):
    args, env, output = prepare(case, directory, python)
    result = invoke(python, script, args, directory, env, "cli")
    expected = case["old_expect"] if historical else case["expect"]
    if expected.get("special") == "huge_integer":
        if accepts_historical_integer(python, directory, env):
            expected = {
                "exit": 1,
                "fields": {
                    "api_consistent": True,
                    "files/0/state": "validated-api-patch",
                },
                "stderr": "empty",
                "output": False,
            }
        else:
            ok = (
                result["exit"] == 1
                and "ValueError" in result["stderr"]
                and "integer string conversion" in result["stderr"]
                and not result["stdout"]
            )
            return [] if ok else ["old huge integer signature differs"]
    if expected.get("special") == "deep":
        ok = (
            result["exit"] == 1
            and "RecursionError" in result["stderr"]
            and not result["stdout"]
        )
        return [] if ok else ["old recursion signature differs"]
    if (
        case["target"] == "artifact_evidence"
        and case["recipe"] == "roundtrip"
        and result["exit"] == 0
    ):
        producer_expect = {
            "exit": 0,
            "fields": {"generated_files": 4, "evidence": "not_assessed"},
            "stderr": "empty",
            "output": True,
        }
        producer = check(result, producer_expect, output)
        if producer:
            return producer
        (directory / "generated.json").write_bytes(output.read_bytes())
        result = invoke(
            python,
            script,
            ["verify", str(output), "--contract", args[1]],
            directory,
            env,
            "reader",
        )
    problems = check(result, expected, output)
    if expected.get("retain"):
        problems.extend(retention(result, case["fixture"]))
    if case["target"] == "pr_file_diff":
        call_log = directory / "calls.jsonl"
        calls = (
            call_log.read_text(encoding="utf-8").splitlines()
            if call_log.exists()
            else []
        )
        if len(calls) != 3 and not historical:
            problems.append("fake gh did not serve all three saved responses")
    return problems
