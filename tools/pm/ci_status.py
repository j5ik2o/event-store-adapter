#!/usr/bin/env python3
"""Manual read-only CI evidence probe. See ci_status.md."""

import argparse
import datetime
import json
import re
import sys
from pathlib import Path
from urllib.parse import quote

from ci_status_probe import (
    FAILURE_CONCLUSIONS,
    LIFECYCLE_STATUSES,
    Probe,
    decode_json,
    outcome,
    positive_id,
    reference_id,
    required_contexts,
)


def check_rows(probe, head, kinds, statuses):
    for kind, rows in kinds.items():
        ids = set()
        for row in rows:
            lifecycle = row.get("status")
            nullable_status = lifecycle is None and kind in ("suites", "runs")
            if "status" not in row or (
                not nullable_status
                and (
                    not isinstance(lifecycle, str)
                    or lifecycle not in LIFECYCLE_STATUSES
                )
            ):
                probe.errors.append(
                    {
                        "reason": "invalid_lifecycle_status",
                        "kind": kind,
                        "id": row.get("id"),
                    }
                )
            identifier = positive_id(row.get("id"))
            if identifier is None or identifier in ids or row.get("head_sha") != head:
                probe.errors.append(
                    {
                        "reason": "duplicate_or_foreign_head",
                        "kind": kind,
                        "id": row.get("id"),
                    }
                )
            if identifier is not None:
                ids.add(identifier)
    for row in kinds["checks"]:
        for field in ["app", "check_suite"]:
            if reference_id(row, field) is None:
                probe.errors.append(
                    {
                        "reason": "invalid_check_reference",
                        "field": field,
                        "id": row.get("id"),
                    }
                )
    for run in kinds["runs"]:
        if "check_suite_id" in run and positive_id(run["check_suite_id"]) is None:
            probe.errors.append(
                {"reason": "invalid_workflow_suite_reference", "id": run.get("id")}
            )
    status_ids, status_contexts = set(), set()
    for row in statuses:
        identifier, context = positive_id(row.get("id")), row.get("context")
        if identifier is None or identifier in status_ids:
            probe.errors.append({"reason": "invalid_or_duplicate_status_id"})
        else:
            status_ids.add(identifier)
        if not isinstance(context, str) or not context:
            probe.errors.append({"reason": "invalid_status_context"})
        elif context in status_contexts:
            probe.errors.append(
                {"reason": "duplicate_status_context", "context": context}
            )
        else:
            status_contexts.add(context)


def _collect_jobs(probe, root, runs):
    jobs = []
    for run in runs:
        run["observed_job_count"] = 0
        run_id, attempt = (
            positive_id(run.get("id")),
            positive_id(run.get("run_attempt")),
        )
        if run_id is None or attempt is None:
            probe.errors.append(
                {"reason": "invalid_workflow_run_identity", "id": run.get("id")}
            )
            continue
        rows = probe.listing(
            root
            + "/actions/runs/"
            + str(run_id)
            + "/attempts/"
            + str(attempt)
            + "/jobs?per_page=100",
            "jobs",
        )
        run["observed_job_count"] = len(rows)
        for row in rows:
            if (
                positive_id(row.get("run_id")) != run_id
                or positive_id(row.get("run_attempt")) != attempt
            ):
                probe.errors.append(
                    {"reason": "foreign_job_run_or_attempt", "id": row.get("id")}
                )
        jobs.extend(rows)
    return jobs


def _evaluate_gate(required, checks, statuses, config_known, has_errors):
    gate = []
    for req in required:
        matches = [
            x
            for x in checks
            if x.get("name") == req["context"]
            and (req["app_id"] in (None, -1) or reference_id(x, "app") == req["app_id"])
        ]
        states = [outcome(x) for x in matches]
        states.extend(
            outcome(x, True) if req["app_id"] in (None, -1) else "unknown"
            for x in statuses
            if x.get("context") == req["context"]
        )
        accepted = (
            bool(states)
            and len(matches) <= 1
            and all(x in ("success", "skipped", "neutral") for x in states)
        )
        gate.append(dict(req, observed=states or ["absent"], accepted=accepted))
    policy = (
        "unknown"
        if not config_known or has_errors
        else (
            "none"
            if not gate
            else "accepted"
            if all(x["accepted"] for x in gate)
            else "not_accepted"
        )
    )
    return gate, policy


def _annotate_suites(suites, checks, runs):
    for suite in suites:
        suite_id = positive_id(suite.get("id"))
        suite["observed_check_count"] = 0
        suite["observed_actions_job_count"] = 0
        if suite_id is not None:
            suite["observed_check_count"] = sum(
                reference_id(x, "check_suite") == suite_id for x in checks
            )
            suite["observed_actions_job_count"] = sum(
                x["observed_job_count"]
                for x in runs
                if positive_id(x.get("check_suite_id")) == suite_id
            )


def _execution_state(probe, checks, statuses, suites, runs, jobs):
    observations = [outcome(x) for rows in (checks, suites, runs, jobs) for x in rows]
    observations += [outcome(x, True) for x in statuses]
    failed = any(x in FAILURE_CONCLUSIONS for x in observations) or any(
        x.get("conclusion") in FAILURE_CONCLUSIONS
        for rows in (checks, suites, runs, jobs)
        for x in rows
    )
    empty_suite = any(x["observed_check_count"] == 0 for x in suites)
    execution = (
        "unknown"
        if probe.errors
        else "failure"
        if failed
        else (
            "success"
            if jobs
            and observations
            and all(x == "success" for x in observations)
            and not empty_suite
            and all(x["observed_job_count"] > 0 for x in runs)
            else "incomplete"
        )
    )
    return execution, failed


def _actual_jobs_state(probe, jobs):
    if probe.errors:
        return "unknown"
    if not jobs:
        return "absent"
    if all(outcome(x) == "success" for x in jobs):
        return "success"
    if any(
        outcome(x) in ("failure", "timed_out", "cancelled", "action_required")
        for x in jobs
    ):
        return "failure"
    return "incomplete"


def evaluate(probe):
    c = probe.capture
    root = "repos/" + c["repository"]
    head, branch = c["head"], quote(c["branch"], safe="")
    protected, required = required_contexts(probe, root, branch)
    config_known = not probe.errors and protected is not None
    checks = probe.listing(
        root + "/commits/" + head + "/check-runs?per_page=100&filter=latest",
        "check_runs",
    )
    statuses = probe.listing(
        root + "/commits/" + head + "/status?per_page=100", "statuses"
    )
    suites = probe.listing(
        root + "/commits/" + head + "/check-suites?per_page=100", "check_suites"
    )
    runs = probe.listing(
        root + "/actions/runs?head_sha=" + head + "&per_page=100", "workflow_runs"
    )
    jobs = _collect_jobs(probe, root, runs)
    check_rows(
        probe,
        head,
        {"checks": checks, "suites": suites, "runs": runs, "jobs": jobs},
        statuses,
    )
    gate, policy = _evaluate_gate(
        required, checks, statuses, config_known, bool(probe.errors)
    )
    _annotate_suites(suites, checks, runs)
    execution, failed = _execution_state(probe, checks, statuses, suites, runs, jobs)
    return {
        "schema_version": 1,
        "repository": c["repository"],
        "head": head,
        "branch": c["branch"],
        "captured_at": c["captured_at"],
        "configuration": {
            "state": "known" if config_known else "unknown",
            "protected": protected,
            "required_contexts": required,
        },
        "required_gate": {
            "state": policy,
            "contexts": gate,
            "scope": "status contexts only; not merge eligibility",
        },
        "execution": {"state": execution, "observed_failure": failed},
        "actual_jobs": {"state": _actual_jobs_state(probe, jobs)},
        "test_execution": {
            "state": "unverified",
            "reason": "Job and step names do not prove test contents or nonzero tests.",
            "successful_job_ids": [
                positive_id(x.get("id"))
                for x in jobs
                if positive_id(x.get("id")) is not None and outcome(x) == "success"
            ],
        },
        "counts": {
            "check_runs": len(checks),
            "commit_statuses": len(statuses),
            "suites": len(suites),
            "workflow_runs": len(runs),
            "jobs": len(jobs),
        },
        "check_runs": checks,
        "commit_statuses": statuses,
        "suites": suites,
        "workflow_runs": runs,
        "jobs": jobs,
        "acquisition_errors": probe.errors,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo")
    parser.add_argument("--head")
    parser.add_argument("--branch", help="Target branch whose required contexts apply")
    parser.add_argument("--replay", type=Path)
    parser.add_argument(
        "--save", type=Path, help="Save GET response capture, without request headers"
    )
    args = parser.parse_args()
    try:
        if args.replay:
            if args.repo or args.head or args.branch:
                raise ValueError("--replay cannot be combined with live target flags")
            capture = decode_json(args.replay.read_text())
        else:
            missing = [
                flag
                for flag, value in [
                    ("--repo", args.repo),
                    ("--head", args.head),
                    ("--branch", args.branch),
                ]
                if not value
            ]
            if missing:
                raise ValueError("required target arguments: " + ", ".join(missing))
            capture = {
                "schema_version": 1,
                "repository": args.repo,
                "head": args.head,
                "branch": args.branch,
                "captured_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "responses": {},
            }
        if (
            type(capture["schema_version"]) is not int
            or capture["schema_version"] != 1
            or not re.fullmatch(r"[\w.-]+/[\w.-]+", capture["repository"] or "")
            or not re.fullmatch(r"[0-9a-f]{40}", capture["head"] or "")
            or not capture["branch"]
            or not isinstance(capture.get("captured_at"), str)
            or not capture["captured_at"]
            or not isinstance(capture["responses"], dict)
        ):
            raise ValueError("invalid capture or target")
        probe = Probe(capture, live=not args.replay)
        report = evaluate(probe)
        if args.save:
            args.save.write_text(json.dumps(capture, indent=2) + "\n")
        print(json.dumps(report, indent=2))
        code = (
            2 if probe.errors else 0 if report["execution"]["state"] == "success" else 1
        )
        if code:
            print(
                "CI execution is not established as successful; inspect JSON evidence.",
                file=sys.stderr,
            )
        return code
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        RecursionError,
    ) as exc:
        print(
            json.dumps(
                {
                    "schema_version": 1,
                    "execution": {"state": "unknown"},
                    "error": "invalid_input_or_response",
                }
            )
        )
        print(
            "Invalid input, response, or output path: "
            + type(exc).__name__
            + ": "
            + str(exc),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    sys.exit(main())
