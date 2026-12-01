-- A project owner can authorize the same exact frozen scope beyond the one-day trial.
-- The trial remains immutable. Subscription, source, policy, model and budget gates
-- are independently rechecked at use time. Revocation never restores the old trial.
CREATE TABLE app.sa_group_project_grants (
    trial_id uuid NOT NULL REFERENCES app.sa_coding_trial_authorizations,
    revision bigint NOT NULL CHECK (revision > 0),
    enabled boolean NOT NULL,
    valid_until timestamptz NOT NULL,
    review_ref text NOT NULL CHECK (length(review_ref) BETWEEN 1 AND 256),
    signed_by uuid NOT NULL REFERENCES app.web_accounts(user_id),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (trial_id, revision),
    CHECK (NOT enabled OR valid_until > created_at)
);
CREATE TRIGGER sa_group_project_grants_immutable BEFORE UPDATE OR DELETE
    ON app.sa_group_project_grants FOR EACH ROW
    EXECUTE FUNCTION app.protect_source_contract_fact();

CREATE VIEW app.sa_group_effective_authorizations AS
SELECT t.trial_id, t.project_id, t.source_instance_id, t.source_revision, t.policy_id,
       t.policy_revision, t.profile_sha256, t.repository, t.base_commit, t.registration_sha256,
       t.h12_commit, t.h12_source_sha256, t.h12_evidence_sha256, t.manifest_sha256, t.signed_by,
       t.review_sha256, t.maximum_project_micros, coalesce(g.created_at,t.valid_from) AS valid_from,
       coalesce(g.valid_until,t.valid_until) AS valid_until
FROM app.sa_coding_trial_authorizations t
LEFT JOIN LATERAL (
    SELECT * FROM app.sa_group_project_grants
    WHERE trial_id=t.trial_id ORDER BY revision DESC LIMIT 1
) g ON true
WHERE g.enabled IS DISTINCT FROM false;

-- Same narrow upgrade technique as 0055. Preserve the rest of the mandate guard.
DO $migration$
DECLARE
    original text := pg_get_functiondef('app.sa_coding_binding_guard()'::regprocedure);
    old_source text := 'FROM app.sa_coding_trial_authorizations trial';
BEGIN
    IF (length(original)-length(replace(original,old_source,'')))/length(old_source) <> 1 THEN
        RAISE EXCEPTION 'expected one frozen-scope authorization check';
    END IF;
    EXECUTE replace(original,old_source,'FROM app.sa_group_effective_authorizations trial');
END
$migration$;
