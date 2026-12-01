"""Operator-provisioned, read-only Feishu requester credentials for the review route."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator
from starlette.requests import Request

from mgar_v3.domain import DomainError, Model
from mgar_v3.super_agent.source_operations_client import private_model


class ReviewReader(Model):
    identity_id: UUID
    source_instance_id: UUID
    project_id: str = Field(min_length=1, max_length=200)
    repository: str = Field(pattern=r"^[a-z0-9_.-]+/[a-z0-9_.-]+$", max_length=200)
    token_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    valid_until: AwareDatetime


class ReviewReaders(Model):
    schema_version: Literal["sa22-review-readers-v1"]
    readers: tuple[ReviewReader, ...] = Field(max_length=256)

    @model_validator(mode="after")
    def unique(self) -> Self:
        if len({r.identity_id for r in self.readers}) != len(self.readers) or len(
            {r.token_sha256 for r in self.readers}
        ) != len(self.readers):
            raise ValueError("Review credentials must belong to one distinct source identity")
        return self


def permitted_origin(request: Request, origin: str | None) -> bool:
    if request.url.scheme == "https" and origin == f"https://{request.url.netloc}":
        return True
    if request.url.scheme not in {"http", "https"} or not request.client:
        return False
    try:
        peer = ipaddress.ip_address(request.client.host)
    except ValueError:
        return False
    if not peer.is_loopback:
        return False
    return request.url.hostname in {"localhost", "127.0.0.1", "::1"} or (
        origin == f"https://{request.url.netloc}"
        and request.headers.getlist("x-mgar-review-tls") == ["1"]
    )


def authenticate_reader(path: Path, header: str) -> ReviewReader:
    unauthorized = DomainError("GROUP_REVIEW_LOGIN", "Review credentials required", 401)
    scheme, _, encoded = header.partition(" ")
    if scheme.lower() != "basic" or len(encoded) > 256:
        raise unauthorized
    try:
        identity, _, token = base64.b64decode(encoded, validate=True).decode("ascii").partition(":")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            raise unauthorized
        identity_id = UUID(identity)
        readers = private_model(path, ReviewReaders)
    except ValueError:
        raise unauthorized from None
    token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
    now = datetime.now(UTC)
    for reader in readers.readers:
        if (
            hmac.compare_digest(reader.token_sha256, token_hash)
            and reader.identity_id == identity_id
            and now < reader.valid_until
        ):
            return reader
    raise unauthorized
