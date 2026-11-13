from alembic import op

revision = "0001"
down_revision = None


def upgrade():
    op.execute("""
    CREATE TABLE users (
        id uuid PRIMARY KEY, issuer text NOT NULL, subject text NOT NULL,
        admin boolean NOT NULL DEFAULT false, UNIQUE (issuer, subject)
    );
    CREATE TABLE storages (
        id text PRIMARY KEY, endpoint text NOT NULL UNIQUE, tls_ref text NOT NULL,
        enabled boolean NOT NULL, ready boolean NOT NULL DEFAULT false,
        observed_at timestamptz
    );
    CREATE TABLE workers (
        id text PRIMARY KEY, node_id text NOT NULL UNIQUE, endpoint text NOT NULL UNIQUE,
        tls_ref text NOT NULL, slots integer NOT NULL CHECK (slots > 0),
        enabled boolean NOT NULL, ready boolean NOT NULL DEFAULT false,
        capabilities jsonb, observed_at timestamptz
    );
    CREATE TABLE worker_storages (
        worker_id text REFERENCES workers, storage_id text REFERENCES storages,
        PRIMARY KEY (worker_id, storage_id)
    );
    CREATE TABLE projects (
        id uuid PRIMARY KEY, owner_id uuid NOT NULL REFERENCES users,
        storage_id text NOT NULL REFERENCES storages, name text NOT NULL,
        quota_policy text NOT NULL, status text NOT NULL, binding jsonb
    );
    CREATE TABLE sessions (
        id uuid PRIMARY KEY, project_id uuid NOT NULL REFERENCES projects,
        worker_id text NOT NULL REFERENCES workers, scope text NOT NULL,
        native_id text NOT NULL, agent_type text NOT NULL DEFAULT 'ocean-test',
        harness_version text NOT NULL DEFAULT 'test-v1',
        status text NOT NULL, reason text, revision bigint NOT NULL DEFAULT 0,
        phase text NOT NULL DEFAULT 'browser', grant_id text, epoch integer,
        grant_secret bytea, deadline double precision, generation uuid,
        writers_stopped boolean NOT NULL DEFAULT false,
        checkpoint_confirmed boolean NOT NULL DEFAULT false,
        cleanup_confirmed boolean NOT NULL DEFAULT false,
        fenced boolean NOT NULL DEFAULT false, observed_at timestamptz
    );
    CREATE TABLE operations (
        id uuid PRIMARY KEY, actor_id uuid NOT NULL REFERENCES users,
        idem_scope text NOT NULL, idem_key text NOT NULL, fingerprint bytea NOT NULL,
        trace_id uuid NOT NULL, kind text NOT NULL, project_id uuid REFERENCES projects,
        session_id uuid REFERENCES sessions, scope text, target text, input_secret bytea NOT NULL,
        status text NOT NULL DEFAULT 'Queued', stage text NOT NULL DEFAULT 'accepted',
        result jsonb, error_code text, outcome_known boolean NOT NULL DEFAULT true,
        observation_attempts integer NOT NULL DEFAULT 0,
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        next_attempt_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        UNIQUE (actor_id, idem_scope, idem_key)
    );
    CREATE INDEX operations_schedule ON operations (next_attempt_at, created_at)
        WHERE status IN ('Queued', 'Running');
    CREATE INDEX operations_project ON operations (project_id, created_at);
    CREATE INDEX operations_session ON operations (session_id, created_at);
    CREATE TABLE directory_locks (
        session_id uuid PRIMARY KEY REFERENCES sessions, project_id uuid NOT NULL REFERENCES projects,
        scope text NOT NULL, state text NOT NULL DEFAULT 'Held'
    );
    CREATE INDEX directory_locks_project ON directory_locks (project_id);
    CREATE TABLE reservations (
        session_id uuid PRIMARY KEY REFERENCES sessions, worker_id text NOT NULL REFERENCES workers,
        slot integer NOT NULL CHECK (slot > 0), operation_id uuid NOT NULL REFERENCES operations,
        state text NOT NULL DEFAULT 'Held', UNIQUE (worker_id, slot)
    );
    CREATE TABLE rpc_steps (
        id uuid PRIMARY KEY, operation_id uuid NOT NULL REFERENCES operations,
        name text NOT NULL, service text NOT NULL, method text NOT NULL,
        envelope_secret bytea NOT NULL, attempts integer NOT NULL DEFAULT 0,
        status text NOT NULL DEFAULT 'Pending', ack jsonb, response_secret bytea,
        error_code text, outcome_known boolean NOT NULL DEFAULT true,
        UNIQUE (operation_id, name)
    );
    CREATE TABLE rpc_attempts (
        step_id uuid REFERENCES rpc_steps, attempt integer NOT NULL CHECK (attempt > 0),
        sent_at timestamptz NOT NULL DEFAULT clock_timestamp(), responded_at timestamptz,
        status text NOT NULL DEFAULT 'Sent', error_code text, PRIMARY KEY (step_id, attempt)
    );
    CREATE TABLE diagnostics (
        kind text NOT NULL, resource text NOT NULL, code text NOT NULL,
        observed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY (kind, resource)
    );
    CREATE TABLE authority_status (
        singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
        ready boolean NOT NULL, observed_at timestamptz NOT NULL, backend_pid integer NOT NULL
    );
    """)


def downgrade():
    op.execute("""
    DROP TABLE authority_status, diagnostics, rpc_attempts, rpc_steps, reservations, directory_locks,
        operations, sessions, projects, worker_storages, workers, storages, users
    """)
