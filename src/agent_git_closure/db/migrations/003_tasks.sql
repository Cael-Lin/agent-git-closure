-- 任务只引用已保存的 issue 快照，镜像、检查命令和超时在创建时冻结。
CREATE TABLE agc_tasks (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    instance TEXT NOT NULL,
    repository_id BIGINT NOT NULL,
    issue_number BIGINT NOT NULL CHECK (issue_number > 0),
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
    image TEXT NOT NULL CHECK (length(image) BETWEEN 1 AND 300),
    checks JSONB NOT NULL CHECK (jsonb_typeof(checks) = 'array' AND jsonb_array_length(checks) > 0),
    check_timeout_seconds INTEGER NOT NULL CHECK (check_timeout_seconds > 0),
    workspace TEXT,
    base_branch TEXT,
    base_sha TEXT,
    report_path TEXT,
    error TEXT,
    lease_owner TEXT,
    lease_expires_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    CONSTRAINT agc_tasks_issue_fkey FOREIGN KEY (instance, repository_id, issue_number)
        REFERENCES agc_issues (instance, repository_id, number)
);

-- 同一 issue 同时只允许一个活动任务，结束后可以重新创建。
CREATE UNIQUE INDEX agc_tasks_active_identity_key
    ON agc_tasks (instance, repository_id, issue_number)
    WHERE status IN ('queued', 'running');

CREATE INDEX agc_tasks_status_idx ON agc_tasks (status, created_at DESC);
