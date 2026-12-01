"""Operate the local group controller with an existing private owner session."""

import argparse
import sys
from pathlib import Path
from uuid import UUID

import httpx
from pydantic import SecretStr

from mgar_v3.domain import Model
from mgar_v3.super_agent.source_group_grants import GroupGrantChange
from mgar_v3.super_agent.source_operations_client import private_model
from mgar_v3.web_access import SESSION_COOKIE


class Session(Model):
    owner_cookie: SecretStr


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", required=True, type=Path, help="0600 JSON with owner_cookie")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    commands.add_parser("install-profile")
    grant = commands.add_parser("grant")
    grant.add_argument("trial_id", type=UUID)
    grant.add_argument("--change", type=Path, help="owner decision JSON, omit to read")
    args = parser.parse_args()
    root = "http://127.0.0.1:18080"
    path = "/api/v3/source-operations/group"
    with httpx.Client(
        base_url=root,
        trust_env=False,
        timeout=60,
        cookies={
            SESSION_COOKIE: private_model(args.session, Session).owner_cookie.get_secret_value()
        },
    ) as client:
        session = client.get("/api/v3/auth/session")
        session.raise_for_status()
        token = session.json().get("csrf_token")
        if not token:
            sys.exit("Owner session expired")
        headers = {"Origin": root, "X-CSRF-Token": token}
        if args.command == "status":
            response = client.get(path)
        elif args.command == "install-profile":
            response = client.post(path + "/profile", headers=headers)
        else:
            path += "/grants/" + str(args.trial_id)
            if args.change:
                change = GroupGrantChange.model_validate_json(args.change.read_bytes())
                response = client.put(path, json=change.model_dump(mode="json"), headers=headers)
            else:
                response = client.get(path)
        print(response.text)
        return int(not response.is_success)


if __name__ == "__main__":
    raise SystemExit(main())
