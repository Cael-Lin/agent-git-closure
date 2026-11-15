CREATE TABLE agc_repositories (
    instance TEXT NOT NULL,
    repository_id BIGINT NOT NULL CHECK (repository_id > 0),
    full_name TEXT NOT NULL,
    PRIMARY KEY (instance, repository_id)
);

CREATE TABLE agc_issues (
    instance TEXT NOT NULL,
    repository_id BIGINT NOT NULL,
    number BIGINT NOT NULL CHECK (number > 0),
    updated_at TIMESTAMPTZ NOT NULL,
    snapshot JSONB NOT NULL CHECK (jsonb_typeof(snapshot) = 'object'),
    PRIMARY KEY (instance, repository_id, number),
    FOREIGN KEY (instance, repository_id)
        REFERENCES agc_repositories (instance, repository_id)
);

CREATE INDEX agc_issues_updated_at_idx ON agc_issues
    (updated_at DESC, repository_id, number DESC);

CREATE TABLE agc_deliveries (
    instance TEXT NOT NULL,
    delivery_id TEXT NOT NULL CHECK (length(delivery_id) BETWEEN 1 AND 200),
    repository_id BIGINT NOT NULL,
    issue_number BIGINT NOT NULL,
    PRIMARY KEY (instance, delivery_id),
    FOREIGN KEY (instance, repository_id, issue_number)
        REFERENCES agc_issues (instance, repository_id, number)
        DEFERRABLE INITIALLY DEFERRED
);

CREATE TABLE agc_issue_sync_state (
    instance TEXT NOT NULL,
    repository_id BIGINT NOT NULL,
    sync_cursor TIMESTAMPTZ,
    requested BIGINT NOT NULL DEFAULT 0 CHECK (requested >= 0),
    completed BIGINT NOT NULL DEFAULT 0 CHECK (completed >= 0 AND completed <= requested),
    PRIMARY KEY (instance, repository_id),
    FOREIGN KEY (instance, repository_id)
        REFERENCES agc_repositories (instance, repository_id)
);
