-- Current independent verification and reviewable patch, bound to the producing assignment.
CREATE TABLE app.sa_group_repair_results (
    run_id uuid PRIMARY KEY,
    project_id text COLLATE "C" NOT NULL,
    ticket_id uuid NOT NULL,
    coding_id uuid NOT NULL,
    attempt_id uuid NOT NULL REFERENCES app.sa_coding_attempts(attempt_id),
    execution_epoch bigint NOT NULL CHECK (execution_epoch>0),
    final_tree_sha256 char(64) NOT NULL CHECK (final_tree_sha256 ~ '^[a-f0-9]{64}$'),
    status text NOT NULL CHECK (status IN ('verified','failed','incomplete')),
    repository text NOT NULL,
    patch text NOT NULL,
    report jsonb NOT NULL CHECK (jsonb_typeof(report)='object' AND report->>'status'=status),
    request_sha256 char(64) NOT NULL CHECK (request_sha256 ~ '^[a-f0-9]{64}$'),
    FOREIGN KEY(coding_id,project_id,run_id) REFERENCES app.sa_coding_bindings(coding_id,project_id,run_id),
    FOREIGN KEY(run_id,ticket_id) REFERENCES app.runs(run_id,ticket_id)
);
