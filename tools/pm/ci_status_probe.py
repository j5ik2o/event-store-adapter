"""HTTP/replay probe and response helpers for ci_status.py."""

import copy
import json
import math
import re
import subprocess

LIFECYCLE_STATUSES = (
    "queued",
    "in_progress",
    "completed",
    "waiting",
    "requested",
    "pending",
)
FAILURE_CONCLUSIONS = (
    "failure",
    "error",
    "timed_out",
    "cancelled",
    "action_required",
    "startup_failure",
)


def decode_json(payload):
    def unique_object(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate JSON key")
        return result

    def invalid_constant(value):
        raise ValueError("invalid JSON constant: " + value)

    def finite_float(text):
        value = float(text)
        if not math.isfinite(value):
            raise ValueError("JSON number exceeds supported finite range")
        return value

    return json.loads(
        payload,
        object_pairs_hook=unique_object,
        parse_constant=invalid_constant,
        parse_float=finite_float,
    )


def required_entries(rows, app_key):
    if not isinstance(rows, list):
        raise ValueError("required checks must be a list")
    result = []
    for row in rows:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("context"), str)
            or not row["context"]
            or (row.get(app_key) is not None and type(row[app_key]) is not int)
        ):
            raise ValueError("invalid required check")
        result.append({"context": row["context"], "app_id": row.get(app_key)})
    return result


def positive_id(value):
    return value if type(value) is int and value > 0 else None


def reference_id(row, field):
    reference = row.get(field)
    return positive_id(reference.get("id")) if isinstance(reference, dict) else None


def outcome(row, status=False):
    if status:
        return row.get("state", "unknown")
    if row.get("status") != "completed":
        value = row.get("status")
        return (
            value
            if isinstance(value, str) and value in LIFECYCLE_STATUSES
            else "unknown"
        )
    return row.get("conclusion") or "unknown"


class Probe:
    def __init__(self, capture, live=False):
        self.capture = capture
        self.live = live
        self.errors = []

    def get(self, path):
        responses = self.capture["responses"]
        if self.live and path not in responses:
            try:
                proc = subprocess.run(
                    [
                        "gh",
                        "api",
                        "--hostname",
                        "github.com",
                        "--method",
                        "GET",
                        "--include",
                        "-H",
                        "Accept: application/vnd.github+json",
                        "-H",
                        "X-GitHub-Api-Version: 2026-03-10",
                        path,
                    ],
                    capture_output=True,
                    timeout=45,
                )
                raw = proc.stdout.decode()
                header, body = re.split(r"\r?\n\r?\n", raw, maxsplit=1)
                code = int(header.splitlines()[0].split()[1])
                if proc.returncode and code == 200:
                    raise ValueError("incomplete gh response")
                links = re.findall(r'<([^>]+)>; rel="next"', header)
                links = [x.removeprefix("https://api.github.com/") for x in links]
                responses[path] = {
                    "http_status": code,
                    "body": decode_json(body),
                    "next": links[0] if links else None,
                }
            except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
                responses[path] = {"http_status": None, "body": None, "next": None}
        value = responses.get(path)
        if (
            not isinstance(value, dict)
            or type(value.get("http_status")) is not int
            or value["http_status"] != 200
        ):
            self.errors.append(
                {
                    "path": path,
                    "reason": "unavailable",
                    "http_status": value.get("http_status")
                    if isinstance(value, dict)
                    else None,
                }
            )
            return None
        if "body" not in value:
            self.errors.append({"path": path, "reason": "response_body_missing"})
            return None
        if "next" not in value:
            self.errors.append({"path": path, "reason": "pagination_metadata_missing"})
        elif value["next"] is not None and (
            not isinstance(value["next"], str) or not value["next"]
        ):
            self.errors.append({"path": path, "reason": "invalid_next_page"})
            value = dict(value, next=None)
        try:
            return copy.deepcopy(value)
        except RecursionError:
            self.errors.append({"path": path, "reason": "response_depth_exceeded"})
            return None

    def one(self, path):
        value = self.get(path)
        return value["body"] if value else None

    def listing(self, path, key=None):
        result, seen, total = [], set(), None
        while path:
            if path in seen or len(seen) >= 100:
                self.errors.append({"path": path, "reason": "pagination_loop_or_limit"})
                break
            seen.add(path)
            value = self.get(path)
            if value is None:
                break
            body = value["body"]
            if key and not isinstance(body, dict):
                self.errors.append({"path": path, "reason": "invalid_list"})
                break
            rows = body.get(key) if key and isinstance(body, dict) else body
            if not isinstance(rows, list):
                self.errors.append({"path": path, "reason": "invalid_list"})
                break
            if key == "statuses" and body.get("sha") != self.capture["head"]:
                self.errors.append({"path": path, "reason": "foreign_status_head"})
            if key:
                count = body.get("total_count")
                if type(count) is not int or (total is not None and total != count):
                    self.errors.append(
                        {"path": path, "reason": "invalid_or_changed_total"}
                    )
                total = count
            for row in rows:
                if not isinstance(row, dict):
                    self.errors.append({"path": path, "reason": "invalid_list_row"})
                else:
                    result.append(row)
            next_path = value.get("next")
            if next_path and not next_path.startswith(
                "repos/" + self.capture["repository"] + "/"
            ):
                self.errors.append({"path": path, "reason": "foreign_next_page"})
                break
            path = next_path
        if total is not None and total != len(result):
            self.errors.append({"path": path, "reason": "count_mismatch"})
        return result


def required_contexts(probe, root, branch):
    base = root + "/branches/" + branch
    branch_info = probe.one(base)
    rules = probe.listing(root + "/rules/branches/" + branch + "?per_page=100")
    required = []
    protected = branch_info.get("protected") if isinstance(branch_info, dict) else None
    if type(protected) is not bool:
        protected = None
        probe.errors.append({"path": base, "reason": "invalid_branch_protection_flag"})
    if protected is not False:
        protection = probe.one(base + "/protection")
        if isinstance(protection, dict) and "required_status_checks" in protection:
            checks = protection.get("required_status_checks")
            if checks is not None:
                try:
                    if not isinstance(checks, dict) or not {
                        "checks",
                        "contexts",
                    }.intersection(checks):
                        raise ValueError("invalid required check configuration")
                    entries = required_entries(checks.get("checks", []), "app_id")
                    contexts = checks.get("contexts", [])
                    if not isinstance(contexts, list) or any(
                        not isinstance(x, str) or not x for x in contexts
                    ):
                        raise ValueError("invalid required context names")
                    names = {x["context"] for x in entries}
                    entries.extend(
                        {"context": x, "app_id": None}
                        for x in contexts
                        if x not in names
                    )
                    required.extend(entries)
                except ValueError:
                    probe.errors.append(
                        {"path": base, "reason": "invalid_required_status_checks"}
                    )
        else:
            probe.errors.append({"path": base, "reason": "protection_unknown"})
    for rule in rules:
        kind = rule.get("type")
        if not isinstance(kind, str) or not kind:
            probe.errors.append({"path": base, "reason": "invalid_branch_rule"})
        elif kind == "required_status_checks":
            parameters = rule.get("parameters")
            try:
                if not isinstance(parameters, dict):
                    raise ValueError("invalid required check parameters")
                required.extend(
                    required_entries(
                        parameters.get("required_status_checks"), "integration_id"
                    )
                )
            except ValueError:
                probe.errors.append(
                    {"path": base, "reason": "invalid_required_status_checks"}
                )
        elif kind == "workflows":
            probe.errors.append(
                {"path": base, "reason": "required_workflow_policy_not_evaluated"}
            )
    return protected, required
