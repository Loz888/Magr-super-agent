"""Start and inspect a single zero-paid SA22 observation window on this host."""

import argparse
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from sa22_acceptance import inspect_journal
from sa22_soak import save

from mgar_v3.harness.broker import IsolatedExecutionBroker
from mgar_v3.settings import ROOT, Settings
from mgar_v3.store.migrate import migrate


def start(directory: Path) -> dict:
    # A new directory and database identify one attempt. Never overwrite prior segments.
    base = Settings().database_url.get_secret_value()
    if conninfo_to_dict(base).get("host") != "127.0.0.1":
        raise ValueError("A local controlled PostgreSQL installation is required")
    image = IsolatedExecutionBroker._image_from_lock(ROOT / ".local/r03/sandbox-lock.json")
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    changed = subprocess.check_output(
        ["git", "status", "--porcelain", "--", "src", "migrations", "config", "scripts", "tests",
         "fixtures", "schemas", "web", "eval", "deploy", "pyproject.toml", "uv.lock"],
        cwd=ROOT, text=True,
    )
    if changed:
        raise ValueError("Commit the exact candidate before starting its continuous window")
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    name = "sa22_soak_" + uuid4().hex
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    dsn = make_conninfo(base, dbname=name)
    save(directory / "config.json", {
        "purpose": "SA22_CONTROLLED_SOAK", "project_id": "sa22-cloud-soak",
        "database_url": dsn, "expires_at": (datetime.now(UTC) + timedelta(days=4)).isoformat(),
        "image_id": image,
    })
    migrate(dsn)
    with (directory / "runner.log").open("xb") as log:
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "scripts/sa22_soak.py"), "--config",
             str(directory / "config.json")],
            cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            start_new_session=True,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8",
                 "PYTHONUNBUFFERED": "1"},
        )
    receipt = {"git_commit": revision, "image_id": image, "pid": proc.pid,
               "directory": str(directory), "launched_at": datetime.now(UTC).isoformat()}
    save(directory / "candidate.json", receipt)
    return receipt


def status(directory: Path) -> dict:
    candidate = json.loads((directory / "candidate.json").read_text())
    result = directory / "status.json"
    if not result.exists():
        return {**candidate, "status": "NO_SAMPLES"}
    report = json.loads(result.read_bytes())
    journal = Path(report["segment"]) / "samples.jsonl"
    samples = [json.loads(row) for row in journal.read_bytes().splitlines()]
    audit = inspect_journal(samples)
    if report["status"] == "RUNNING" and (
        datetime.now(UTC) - datetime.fromisoformat(samples[-1]["UTC"]) > timedelta(seconds=180)
    ):
        report["status"] = "INTERRUPTED"
    return {**candidate, **report, **audit, "first_sample": samples[0]["UTC"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "status"))
    parser.add_argument("directory", type=Path, help="private run directory on persistent storage")
    args = parser.parse_args()
    method = start if args.action == "start" else status
    print(json.dumps(method(args.directory.resolve()), indent=2))
