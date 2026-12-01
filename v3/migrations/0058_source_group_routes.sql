-- One applied or shadow group decision per canonical input. No retained message content.
CREATE TABLE app.sa_group_routes (
    input_id uuid NOT NULL,
    project_id text COLLATE "C" NOT NULL,
    source_instance_id uuid NOT NULL,
    mode text NOT NULL CHECK (mode IN ('active','shadow')),
    action text NOT NULL CHECK (action IN ('create','attach','status','cancel','clarify','ignore')),
    reason text NOT NULL,
    coding_id uuid REFERENCES app.sa_coding_bindings(coding_id),
    ticket_id uuid REFERENCES app.tickets(ticket_id),
    run_id uuid REFERENCES app.runs(run_id),
    action_id uuid REFERENCES app.actions(action_id),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (input_id,mode),
    FOREIGN KEY (input_id,source_instance_id,project_id)
        REFERENCES app.source_ingress_inputs(input_id,source_instance_id,project_id)
);
CREATE INDEX sa_group_routes_run ON app.sa_group_routes(run_id) WHERE mode='active';
