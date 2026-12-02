"""Owner-configured, read-only SA22 handoff to a separately installed Harness."""

from __future__ import annotations

import errno
import json
import os
import re
import stat
import subprocess
import tempfile
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Self
from uuid import UUID

from psycopg.types.json import Jsonb
from pydantic import Field, model_validator

from mgar_v3.domain import DomainError, Model, digest
from mgar_v3.harness.contracts import WorkspaceSnapshot
from mgar_v3.super_agent.source_coding_domain import within
from mgar_v3.super_agent.source_group_verifier_exec import installed_matches

if TYPE_CHECKING:
    from mgar_v3.coordination.engine import Connection
    from mgar_v3.harness.workspace import TaskWorkspace
    from mgar_v3.super_agent.source_coding import SourceCoding
    from mgar_v3.super_agent.source_coding_domain import CodingGrant, CodingMandate
    from mgar_v3.super_agent.source_coding_runtime import _Attempt

Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Commit = Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]
CaseId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]{1,100}$")]


class FrozenRepairProbe(Model):
    """One controller-owned regression and the exact requirements it can verify."""

    probe_asset_sha256: Hash
    probe_id: CaseId
    case_ids: tuple[CaseId, ...] = Field(min_length=1, max_length=128)
    expected_failure_id: CaseId
    requirement_sha256s: tuple[Hash, ...] = Field(
        default=(), max_length=128, exclude_if=lambda value: not value
    )

    @model_validator(mode="after")
    def validate_probe(self) -> Self:
        if (self.expected_failure_id not in self.case_ids
                or len(set(self.case_ids)) != len(self.case_ids)):
            raise ValueError("Freeze a distinct case list and its expected failing assertion")
        if len(self.requirement_sha256s) != len(set(self.requirement_sha256s)):
            raise ValueError("Approved requirement hashes must be distinct")
        return self


class RepairVerifierConfig(FrozenRepairProbe):
    """Owner-signed probes for one original repository, tree and environment."""

    python: Path
    harness_checkout: Path
    super_agent_checkout: Path | None = None
    state_root: Path
    probe_root: Path
    image_lock: Path
    repository: str = Field(pattern=r"^[a-z0-9_.-]+/[a-z0-9_.-]+$")
    base_commit: Commit
    baseline_tree: Hash
    super_agent_commit: Commit
    harness_commit: Commit
    image_id: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    existing_tests_hash: Hash
    additional_probes: tuple[FrozenRepairProbe, ...] = Field(
        default=(), max_length=128, exclude_if=lambda value: not value
    )

    @model_validator(mode="after")
    def validate_freeze(self) -> Self:
        assigned = set(self.requirement_sha256s)
        for probe in self.additional_probes:
            if not probe.requirement_sha256s or assigned.intersection(probe.requirement_sha256s):
                raise ValueError("Regressions require exclusively assigned requirements")
            assigned.update(probe.requirement_sha256s)
        if any(not path.is_absolute() for path in (
            self.python, self.harness_checkout, self.state_root, self.probe_root, self.image_lock,
        )):
            raise ValueError("Verifier deployment paths must be absolute")
        if self.super_agent_checkout is not None and not self.super_agent_checkout.is_absolute():
            raise ValueError("Super-Agent checkout must be absolute")
        return self

    def for_requirement(self, requirement: str) -> RepairVerifierConfig | None:
        if requirement in self.requirement_sha256s:
            return self
        for probe in self.additional_probes:
            if requirement in probe.requirement_sha256s:
                return self.model_copy(update={**probe.model_dump(), "additional_probes": ()})
        return None


def requirement_sha256(text: str) -> str:
    # Only the platform's boundary mention is incidental. Code, decorators,
    # email domains, punctuation and whitespace inside the requirement stay exact.
    text = re.sub(r"^@_user_[0-9]+(?=\s|$)", "", text.strip()).strip()
    text = re.sub(r"(?:^|\s)@_user_[0-9]+$", "", text).strip()
    return sha256(text.encode("utf-8")).hexdigest()


def current_requirement(core: SourceCoding, conn: Connection, mandate: CodingMandate) -> str:
    from mgar_v3.super_agent.source_group_routing import group_context

    original = requirement_sha256(core.fresh_context(conn, mandate))
    _, revision = group_context(core.engine, conn, mandate)
    if revision == mandate.context_sha256:
        return original
    # An amended requirement needs its own approval. The context revision binds the
    # exact applicable source references, including bytes omitted from model excerpts.
    return digest({"original_requirement_sha256": original, "group_context_revision": revision})


def unmatched_requirement() -> dict[str, Any]:
    return {"requirement_id": "sa22-independent-regression", "status": "incomplete",
            "checks": [{"requirement_id": "requirement-scope", "status": "missing",
                        "detail": "No frozen independent regression for this task requirement"}]}


def missing(reason: str) -> dict[str, Any]:
    return {"requirement_id": "sa22-independent-regression", "status": "incomplete",
            "checks": [{"requirement_id": "sa22-independent-regression", "status": "missing",
                        "detail": reason}]}


def _tree(snapshot: WorkspaceSnapshot, directory: Path) -> None:
    """Publish only the authorized in-memory UTF-8 snapshot, outside the Worker."""
    if directory.is_dir():
        return  # Harness rehashes every sealed copy before use.
    directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory.parent) as temporary:
        staged = Path(temporary) / "tree"
        staged.mkdir(mode=0o700)
        for name, content in snapshot.files.items():
            dest = staged / name  # Paths were checked by CodingWorkspace's descriptor guard.
            dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            dest.write_bytes(content.encode())
        try:
            os.rename(staged, directory)
        except OSError as exc:
            # A concurrent recovery may have completed the same immutable snapshot.
            if exc.errno not in {errno.ENOTEMPTY, errno.EEXIST} or not directory.is_dir():
                raise


def repair_request(config: RepairVerifierConfig, *, ticket_id: UUID, run_id: UUID,
                   coding_id: UUID, epoch: int, tree: str) -> dict[str, Any]:
    return {
        "schema_version": "sa22-harness-repair-v1",
        "ticket_id": str(ticket_id),
        "run_id": str(run_id),
        "coding_id": str(coding_id),
        "execution_epoch": epoch,
        "repository": config.repository,
        "base_commit": config.base_commit,
        "super_agent_commit": config.super_agent_commit,
        "harness_commit": config.harness_commit,
        "baseline_tree": config.baseline_tree,
        "final_tree": tree,
        "existing_tests_hash": config.existing_tests_hash,
        "image_id": config.image_id,
        "expected_failure_id": config.expected_failure_id,
        "probe": {"schema_version": "harness-public-probe-plan-v1", "plan_id": config.probe_id,
                  "asset_sha256": config.probe_asset_sha256, "runner": "python-json-v1",
                  "case_ids": list(config.case_ids)},
    }


def _freeze_probe(config: RepairVerifierConfig) -> None:
    """Mount a pinned copy, readable by the sandbox uid inside a private host directory."""
    source = config.probe_root / config.probe_asset_sha256 / "probe.py"
    if any(path.is_symlink() for path in (source, *source.parents)):
        raise DomainError("GROUP_REPAIR_PROBE", "Probe registry contains a symlink", 403)
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise DomainError("GROUP_REPAIR_PROBE", "Regular probe asset required", 403)
        data = stream.read(262145)
    if (not 0 < len(data) <= 262144 or sha256(data).hexdigest() != config.probe_asset_sha256):
        raise DomainError("GROUP_REPAIR_PROBE", "Frozen probe content differs", 409)
    directory = config.state_root / "probes" / config.probe_asset_sha256
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=directory) as output:
        output.write(data)
        output.flush()
        os.fsync(output.fileno())
        os.fchmod(output.fileno(), 0o444)
        try:
            os.link(output.name, directory / "probe.py")
        except FileExistsError:
            # An earlier freeze may already be mounted by another verifier.
            # Harness checks its digest and mount identity again before execution.
            pass


def _current_super_agent(config: RepairVerifierConfig) -> bool:
    package = Path(__file__).resolve().parent.parent
    checkout = config.super_agent_checkout or package.parents[2]
    try:
        head = subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "HEAD"],
                                       stderr=subprocess.DEVNULL, timeout=10).decode().strip()
        return head == config.super_agent_commit and installed_matches(checkout, head, package)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def prepare(session: _Attempt, registry: RepairVerifierConfig) -> tuple[RepairVerifierConfig, Path]:
    with session.core.engine.transaction() as conn:
        scope = current_requirement(session.core, conn, session.mandate)
    config = registry.for_requirement(scope)
    if config is None:
        raise DomainError("GROUP_REPAIR_REQUIREMENT", "No frozen regression for this task", 409)
    repository = session.mandate.repository
    if (config.repository != repository.repository or config.base_commit != repository.base_commit
            or config.baseline_tree != repository.materialized_tree_sha256):
        raise DomainError("GROUP_REPAIR_SCOPE", "Verifier freeze differs from signed mandate", 409)
    for authority in (config.python, config.harness_checkout, config.state_root,
                      config.probe_root, config.image_lock):
        if authority.resolve().is_relative_to(session.raw.root.resolve()):
            raise DomainError("GROUP_REPAIR_AUTHORITY", "Verifier inputs overlap Worker", 403)
    if not _current_super_agent(config):
        raise DomainError("GROUP_REPAIR_VERSION", "Installed Super-Agent differs from freeze", 409)
    _freeze_probe(config)
    directory = config.state_root / str(session.request.run_id) / str(session.request.coding_id)
    baseline = directory / ("base-" + config.baseline_tree)
    if not baseline.is_dir():
        snapshot = session.workspace.snapshot()
        if snapshot.tree_hash != config.baseline_tree:
            raise DomainError("GROUP_REPAIR_BASELINE", "Original pre-edit snapshot missing", 409)
        _tree(snapshot, baseline)
    return config, baseline


def _invoke(config: RepairVerifierConfig, *args: str) -> dict[str, Any]:
    launcher = Path(__file__).with_name("source_group_verifier_exec.py")
    result = subprocess.run(
        [str(config.python), "-I", str(launcher), str(config.harness_checkout),
         config.harness_commit, *args],
        cwd=config.state_root, capture_output=True, timeout=1300, check=False,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8",
             "DOCKER_HOST": os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock")},
    )
    if result.returncode not in {0, 1, 2} or len(result.stdout) > 262144:
        raise ValueError("Separate Harness verifier unavailable")
    value = json.loads(result.stdout)
    if (not isinstance(value, dict)
            or value.get("schema_version") != "sa22-harness-repair-result-v1"
            or value.get("status") != ("verified", "failed", "incomplete")[result.returncode]):
        raise ValueError("Unexpected Harness response")
    return value


def evaluate(session: _Attempt, config: RepairVerifierConfig, baseline: Path,
             snapshot: WorkspaceSnapshot) -> dict[str, Any]:
    request = repair_request(config, ticket_id=session.mandate.target.ticket_id,
                             run_id=session.request.run_id, coding_id=session.request.coding_id,
                             epoch=session.request.epoch, tree=snapshot.tree_hash)
    with session.core.engine.transaction() as conn:
        scope = current_requirement(session.core, conn, session.mandate)
    return evaluate_candidate(config, baseline, snapshot, request, requirement=scope)


def evaluate_candidate(config: RepairVerifierConfig, baseline: Path, snapshot: WorkspaceSnapshot,
                       request: dict[str, Any], *, requirement: str | None) -> dict[str, Any]:
    if requirement not in config.requirement_sha256s:
        return unmatched_requirement()
    directory = baseline.parent / digest(request)
    seal = directory / "final"
    _tree(snapshot, seal)
    request_file = directory / "request.json"
    data = json.dumps(request, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    if not request_file.exists():
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as output:
            output.write(data.encode())
        os.replace(output.name, request_file)
    common = ("--request", str(request_file), "--evidence", str(directory / "evidence"))
    try:
        issued = _invoke(config, "verify-repair", *common, "--baseline", str(baseline),
                         "--final", str(seal), "--image-lock", str(config.image_lock),
                         "--probe-root", str(config.state_root / "probes"))
        if issued.get("request") != request or issued.get("request_sha256") != digest(request):
            return missing("Harness returned evidence for a different task or tree")
        if issued["status"] == "incomplete":
            return issued
        refs = [issued.get("baseline_ref"), issued.get("final_ref")]
        if not all(isinstance(ref, str) and re.fullmatch("[0-9a-f]{64}", ref) for ref in refs):
            return missing("Independent phase receipts are missing")
        checked = _invoke(config, "check-repair", *common, "--baseline-ref", str(refs[0]),
                          "--final-ref", str(refs[1]))
        if checked != issued:
            return missing("Registered Harness evidence could not be confirmed")
        if not _current_super_agent(config):
            return missing("Installed Super-Agent changed after the verifier freeze")
        return {**checked, "matched_requirement_sha256": requirement}
    except (DomainError, OSError, ValueError, subprocess.SubprocessError):
        return missing("Independent Harness execution or registered evidence unavailable")


def review_patch(raw: TaskWorkspace, grant: CodingGrant) -> str:
    """Use the original workspace patch format and the current authorized paths."""
    paths = [change["path"] for change in raw.status()]
    if any(not within(path, grant.read_paths) or not within(path, grant.write_paths)
           for path in paths):
        raise DomainError("GROUP_REPAIR_PATCH_SCOPE", "Patch exceeds the original path grant", 403)
    return "".join(raw.diff(path) for path in paths)


def record(session: _Attempt, tree: str, report: dict[str, Any]) -> dict[str, Any]:
    """Fence the final tree and assignment, and commit result plus pending notification."""
    request = session.request
    target = session.mandate.target
    with session.core.engine.transaction() as conn:
        if session.tree() != tree:
            raise DomainError("GROUP_REPAIR_STALE_TREE", "Worker tree changed", 409)
        mandate, _ = session.core.current(conn, session.bearer, request, tree_sha256=tree)
        patch = review_patch(session.raw, mandate.grant)
        if session.tree() != tree:
            raise DomainError("GROUP_REPAIR_STALE_TREE", "Patch tree changed", 409)
        if report["status"] in {"verified", "failed"}:
            scope = current_requirement(session.core, conn, session.mandate)
            registry = session.profile.repair_verifier
            config = registry.for_requirement(scope) if registry else None
            if (config is None or report.get("matched_requirement_sha256") != scope
                    or report.get("request") != repair_request(
                        config, ticket_id=target.ticket_id, run_id=request.run_id,
                        coding_id=request.coding_id, epoch=request.epoch, tree=tree)):
                report = unmatched_requirement()
        save_result(conn, project_id=target.project_id, run_id=request.run_id,
                    ticket_id=target.ticket_id, coding_id=request.coding_id,
                    attempt_id=session.journal.attempt_id, epoch=request.epoch, tree=tree,
                    repository=session.mandate.repository.repository, patch=patch, report=report)
        session.journal.finish(tree)
        session.core.engine.source_notifications.plan_coding_result(conn, request.run_id)
    return report


def save_result(conn: Connection, *, project_id: str, run_id: UUID, ticket_id: UUID,
                coding_id: UUID, attempt_id: UUID, epoch: int, tree: str,
                repository: str, patch: str, report: dict[str, Any]) -> None:
    """Called within the fenced Engine transaction, before proposing the result notice."""
    if report["status"] in {"verified", "failed"}:
        sealed = report.get("request")
        current = {"run_id": str(run_id), "ticket_id": str(ticket_id),
                   "coding_id": str(coding_id), "repository": repository,
                   "execution_epoch": epoch, "final_tree": tree}
        if (not isinstance(sealed, dict) or report.get("request_sha256") != digest(sealed)
                or any(sealed.get(key) != value for key, value in current.items())):
            raise DomainError("GROUP_REPAIR_STALE_RESULT", "Result differs from current seal", 409)
    result = conn.execute(
        "INSERT INTO app.sa_group_repair_results(project_id,run_id,ticket_id,coding_id,"
        "attempt_id,execution_epoch,final_tree_sha256,status,repository,patch,report,"
        "request_sha256) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
        "ON CONFLICT(run_id) DO UPDATE SET attempt_id=excluded.attempt_id,"
        "execution_epoch=excluded.execution_epoch,final_tree_sha256=excluded.final_tree_sha256,"
        "status=excluded.status,patch=excluded.patch,report=excluded.report,"
        "request_sha256=excluded.request_sha256 "
        "WHERE app.sa_group_repair_results.execution_epoch < excluded.execution_epoch OR "
        "(app.sa_group_repair_results.execution_epoch=excluded.execution_epoch AND "
        "app.sa_group_repair_results.final_tree_sha256=excluded.final_tree_sha256 AND "
        "app.sa_group_repair_results.report=excluded.report) RETURNING run_id",
        (project_id, run_id, ticket_id, coding_id,
         attempt_id, epoch, tree, report["status"],
         repository, patch, Jsonb(report),
         report.get("request_sha256") or digest([str(run_id), epoch, tree])),
    ).fetchone()
    if result is None:
        raise DomainError("GROUP_REPAIR_STALE_RESULT", "Conflicting final result", 409)
