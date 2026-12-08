"""ローカルコンテナだけで DynamoDB の仕様前提を比較する。"""

import argparse
import json
import platform
import signal
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import boto3
import botocore
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from probe_checks import (
    batch_get,
    clean_response,
    pagination,
    require,
    setup,
    sparse_gsi,
    streams,
    transaction,
    ttl,
)

ROOT = Path(__file__).resolve().parent
IMAGES = {
    "A": "localstack/localstack:2.1.0@sha256:74c3cb7cfa3d8a8ea9e786c0974dddf6ea60e7cea91e7a739f93cecafc09a9e2",
    "B": "localstack/localstack:4.14.0@sha256:3ebc37595918b8accb852f8048fef2aff047d465167edd655528065b07bc364a",
    "C": "amazon/dynamodb-local:latest@sha256:ff89bd48ff32cd8d9be5fee8873b65b8854dc408f1afe881be6eb00247bc0dab",
}
LABEL = "event-store-adapter.dynamodb-spike"


def docker(*args, check=True, timeout=60):
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=check, timeout=timeout
    )


def client(service, endpoint):
    # 明示的な資格情報と endpoint により AWS の資格情報探索・接続を避ける。
    return boto3.Session().client(
        service,
        endpoint_url=endpoint,
        aws_access_key_id="dummy",
        aws_secret_access_key="dummy",
        region_name="us-east-1",
        config=Config(
            connect_timeout=2,
            read_timeout=5,
            retries={"total_max_attempts": 1},
            proxies={},
        ),
    )


def _docker_run_args(name, container, image, port):
    args = [
        "run",
        "-d",
        "--name",
        container,
        "--label",
        LABEL,
        "-p",
        f"127.0.0.1::{port}",
    ]
    if name != "C":
        args.extend(
            [
                "-e",
                "SERVICES=dynamodb,dynamodbstreams",
                "-e",
                "EAGER_SERVICE_LOADING=1",
                "-e",
                "DISABLE_EVENTS=1",
                "-e",
                "AWS_ACCESS_KEY_ID=dummy",
                "-e",
                "AWS_SECRET_ACCESS_KEY=dummy",
            ]
        )
    args.append(image)
    if name == "C":
        args.extend(
            [
                "-jar",
                "DynamoDBLocal.jar",
                "-inMemory",
                "-sharedDb",
                "-disableTelemetry",
            ]
        )
    return args


def _start_container(name, container, image, result):
    pull_started = time.monotonic()
    docker("pull", image, timeout=600)
    result["pull_seconds"] = round(time.monotonic() - pull_started, 3)
    inspection = json.loads(docker("image", "inspect", image).stdout)[0]
    result["image_metadata"] = {
        k: inspection.get(k)
        for k in ["Id", "RepoDigests", "Architecture", "Os", "Created"]
    }
    result["image_metadata"]["labels"] = inspection["Config"].get("Labels")
    port = 8000 if name == "C" else 4566
    started = time.monotonic()
    docker(*_docker_run_args(name, container, image, port))
    published = docker("port", container, f"{port}/tcp").stdout.strip()
    require(published.startswith("127.0.0.1:"), "ループバック以外のポートが公開された")
    endpoint = f"http://{published}"
    db, stream = client("dynamodb", endpoint), client("dynamodbstreams", endpoint)
    deadline = started + 180
    while True:
        try:
            db.list_tables()
            break
        except (BotoCoreError, ClientError):
            if time.monotonic() >= deadline:
                raise TimeoutError("DynamoDB の起動待ちが 180 秒を超えた")
            time.sleep(0.25)
    result["startup_seconds"] = round(time.monotonic() - started, 3)
    return db, stream


def run_probe(name, output):
    image = IMAGES[name]
    container = f"dynamodb-spike-{name.lower()}-{uuid.uuid4().hex[:8]}"
    result = {
        "environment": name,
        "image": image,
        "token_required": False,
        "executed_at_utc": datetime.now(timezone.utc).isoformat(),
        "checks": {},
    }
    try:
        db, stream = _start_container(name, container, image, result)
        setup(db)
        checks = {
            "1_update_all_old": lambda e: transaction(db, "Update", e),
            "1_put_all_old": lambda e: transaction(db, "Put", e),
            "2_streams_new_image": lambda e: streams(db, stream, e),
            "3_query_pagination": lambda e: pagination(db, e),
            "4_batch_get_consistent": lambda e: batch_get(db, e),
            "5_sparse_gsi_keys_only": lambda e: sparse_gsi(db, e),
            "6_ttl_enable": lambda e: ttl(db, e),
        }
        for key, probe in checks.items():
            evidence = {}
            check_started = time.monotonic()
            try:
                probe(evidence)
                evidence["status"] = "success"
            except (AssertionError, BotoCoreError, ClientError) as exc:
                evidence.update(status="failure", error=str(exc))
                if isinstance(exc, ClientError):
                    evidence["error_response"] = clean_response(exc.response)
            evidence["seconds"] = round(time.monotonic() - check_started, 3)
            result["checks"][key] = evidence
            print(f"{name} {key}: {evidence['status']}", flush=True)
    except Exception as exc:
        result["runner_error"] = str(exc)
        print(f"{name} runner error: {exc}", flush=True)
    finally:
        try:
            logs = docker("logs", container, check=False)
            (output / f"{name}.log").write_text(
                logs.stdout + logs.stderr, encoding="utf-8"
            )
        finally:
            removed = docker("rm", "-f", container, check=False)
            remaining = docker("ps", "-aq", "--filter", f"name=^/{container}$")
            result["container_removed"] = (
                removed.returncode == 0 and not remaining.stdout.strip()
            )
        (output / f"{name}.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return result


def handle_sigterm(*_):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment", choices=["all", *IMAGES], default="all")
    parser.add_argument(
        "--output", default="results", help="このスパイク配下の結果保存先"
    )
    args = parser.parse_args()
    output = (ROOT / args.output).resolve()
    require(
        output.is_relative_to(ROOT) and output != ROOT,
        "結果はスパイク配下のサブディレクトリに保存する",
    )
    output.mkdir(parents=True, exist_ok=True)
    # SIGTERM でも finally を通し、所有するコンテナを片付ける。
    signal.signal(signal.SIGTERM, handle_sigterm)
    manifest = {
        "executed_at_utc": datetime.now(timezone.utc).isoformat(),
        "host": platform.platform(),
        "python": platform.python_version(),
        "boto3": boto3.__version__,
        "botocore": botocore.__version__,
        "environments": list(IMAGES)
        if args.environment == "all"
        else [args.environment],
        "docker_version": docker("version", "--format", "{{json .}}").stdout.strip(),
    }
    (output / "run.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    results = [
        run_probe(name, output)
        for name in (IMAGES if args.environment == "all" else [args.environment])
    ]
    # 能力差の failure は比較結果。起動・実行基盤の失敗と後片付け失敗だけ終了コードを変える。
    return int(any("runner_error" in r or not r["container_removed"] for r in results))


if __name__ == "__main__":
    raise SystemExit(main())
