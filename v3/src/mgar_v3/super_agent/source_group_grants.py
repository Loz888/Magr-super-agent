"""Owner decisions for an exact repository/profile scope; budgets stay on their original ledger."""

from typing import TYPE_CHECKING, Annotated, Any
from uuid import UUID

from pydantic import AwareDatetime, Field

from mgar_v3.domain import DomainError, Model

if TYPE_CHECKING:
    from mgar_v3.coordination.engine import Connection, Engine


class GroupGrantChange(Model):
    expected_revision: Annotated[int, Field(ge=0)]
    enabled: bool = Field(strict=True)
    valid_until: AwareDatetime
    review_ref: Annotated[str, Field(min_length=1, max_length=256)]


def effective_authorization(
    conn: "Connection", trial_id: UUID, project: str
) -> dict[str, Any] | None:
    available = conn.execute(
        "SELECT to_regclass('app.sa_group_effective_authorizations') AS t"
    ).fetchone()
    if available and available["t"]:
        return conn.execute(
            "SELECT * FROM app.sa_group_effective_authorizations "
            "WHERE trial_id=%s AND project_id=%s",
            (trial_id, project),
        ).fetchone()
    return conn.execute(
        "SELECT * FROM app.sa_coding_trial_authorizations WHERE trial_id=%s AND project_id=%s",
        (trial_id, project),
    ).fetchone()


def project_grant(
    engine: "Engine",
    cookie: str,
    trial_id: UUID,
    change: GroupGrantChange | None = None,
) -> dict[str, Any]:
    with engine.transaction() as conn:
        owner = engine.source_coding._console(conn, cookie)
        trial = conn.execute(
            "SELECT * FROM app.sa_coding_trial_authorizations WHERE trial_id=%s AND project_id=%s "
            "AND signed_by=%s FOR UPDATE",
            (trial_id, engine.settings.project_id, owner),
        ).fetchone()
        if trial is None:
            raise DomainError("GROUP_GRANT_SCOPE", "Unknown owner authorization", 403)
        history = conn.execute(
            "SELECT revision,enabled,valid_until,review_ref,signed_by,created_at "
            "FROM app.sa_group_project_grants WHERE trial_id=%s ORDER BY revision DESC LIMIT 1",
            (trial_id,),
        ).fetchone()
        if change:
            revision = history["revision"] if history else 0
            if revision != change.expected_revision:
                raise DomainError("GROUP_GRANT_STALE", "Review the current grant revision", 409)
            if change.enabled:
                policy = engine.source_policies._current(conn, trial["policy_id"])
                source = engine.source_correlations.identities.registry._instance(
                    conn, trial["source_instance_id"]
                )
                if (
                    policy["revoked"]
                    or trial["policy_revision"] != policy["current_revision"]
                    or trial["source_revision"] != source.revision
                    or change.valid_until <= engine.source_ingress.now(conn)
                ):
                    raise DomainError("GROUP_GRANT_SCOPE", "Current owner scope required", 403)
            history = conn.execute(
                "INSERT INTO app.sa_group_project_grants "
                "(trial_id,revision,enabled,valid_until,review_ref,signed_by) "
                "VALUES (%s,%s,%s,%s,%s,%s) RETURNING revision,enabled,valid_until,review_ref,"
                "signed_by,created_at",
                (
                    trial_id,
                    revision + 1,
                    change.enabled,
                    change.valid_until,
                    change.review_ref,
                    owner,
                ),
            ).fetchone()
        return {
            "trial": trial,
            "project_grant": history,
            "revision": history["revision"] if history else 0,
        }
