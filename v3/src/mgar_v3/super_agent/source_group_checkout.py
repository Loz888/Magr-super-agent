"""Verify the local Git origins and the exact H03 file set before signing or restoring a profile."""

import hashlib
import os
import stat
from pathlib import Path

from pydantic import Field

from mgar_v3.domain import DomainError, Model
from mgar_v3.harness.workspace import (
    _SKIP_PARTS,
    WorkspaceLimits,
    _blob_id,
    _git,
    _scan,
    _tree_hash,
)
from mgar_v3.repository_analysis.domain import parse_repository_url


class GroupProjection(Model):
    upstream_checkout: Path
    materialized_commit: str = Field(pattern=r"^[a-f0-9]{40}$")
    materialized_tree_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


def _deny() -> DomainError:
    return DomainError("GROUP_CHECKOUT_MISMATCH", "Checkout differs from the frozen profile", 409)


def _read_git(root: Path, *args: str) -> str:
    return _git(root, ["--no-replace-objects", *args], hooks=Path("/dev/null"))


def check_checkout(
    source: Path,
    state_root: Path,
    repository: str,
    commit: str,
    upstream_tree: str,
    projection: GroupProjection | None,
) -> tuple[str, str]:
    """Return the immutable commit and H03 tree expected of the registered snapshot."""
    upstream = projection.upstream_checkout if projection else source
    expected = projection.materialized_commit if projection else commit
    try:
        for root in {source, upstream}:
            if (
                root != root.resolve(strict=True)
                or not root.is_dir()
                or Path(_read_git(root, "rev-parse", "--show-toplevel")) != root
                or state_root.resolve().is_relative_to(root)
            ):
                raise _deny()
        identity, ref, hinted_commit = parse_repository_url(
            _read_git(upstream, "remote", "get-url", "origin")
        )
        if (
            identity.full_name.lower() != repository
            or ref
            or hinted_commit
            or _read_git(upstream, "rev-parse", "HEAD") != commit
            or _read_git(upstream, "rev-parse", "HEAD^{tree}") != upstream_tree
            or _read_git(source, "rev-parse", "HEAD") != expected
        ):
            raise _deny()

        # Git status omits ignored files and can skip tracked bytes by index flags.
        # Compare the Broker-visible file inventory directly with the commit's blob IDs.
        tracked = {}
        for record in _read_git(source, "ls-tree", "-r", "-z", expected).split("\0"):
            if not record:
                continue
            header, name = record.split("\t", 1)
            mode, kind, blob = header.split(" ")
            if any(part in _SKIP_PARTS for part in Path(name).parts):
                continue
            if kind != "blob" or mode not in {"100644", "100755"}:
                raise _deny()
            tracked[name] = (mode, blob)
        files, links = _scan(source)
        if links or tracked.keys() != files.keys():
            raise _deny()
        byte_limit = WorkspaceLimits().max_file_bytes
        for name, (mode, blob) in tracked.items():
            path = source / name
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_size > byte_limit
                    or bool(info.st_mode & stat.S_IXUSR) != (mode == "100755")
                ):
                    raise _deny()
                data = stream.read(byte_limit + 1)
            if hashlib.sha256(data).hexdigest() != files[name] or _blob_id(data) != blob:
                raise _deny()
        frozen = _tree_hash(files)
        if projection and projection.materialized_tree_sha256 != frozen:
            raise _deny()
        return expected, frozen
    except (DomainError, OSError, ValueError):
        # Git stderr can include local paths or remote URLs with credentials.
        raise _deny() from None
