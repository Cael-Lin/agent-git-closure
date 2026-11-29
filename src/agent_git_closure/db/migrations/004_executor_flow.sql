-- 任务区分基线执行和三角色流程；旧任务保持 baseline，不补造执行器配置。
ALTER TABLE agc_tasks
    ADD COLUMN flow TEXT NOT NULL DEFAULT 'baseline'
        CHECK (flow IN ('baseline', 'agent')),
    ADD COLUMN config_snapshot JSONB
        CHECK (config_snapshot IS NULL OR jsonb_typeof(config_snapshot) = 'object'),
    ADD COLUMN current_round INTEGER NOT NULL DEFAULT 0 CHECK (current_round >= 0),
    ADD COLUMN candidate_sha TEXT,
    ADD COLUMN budget JSONB
        CHECK (budget IS NULL OR jsonb_typeof(budget) = 'object'),
    ADD COLUMN used_cost_usd NUMERIC(12,6) NOT NULL DEFAULT 0
        CHECK (used_cost_usd >= 0),
    ADD COLUMN cancel_requested_at TIMESTAMPTZ,
    ADD COLUMN publish_branch TEXT,
    ADD COLUMN publish_external_id TEXT,
    ADD COLUMN publish_url TEXT;

ALTER TABLE agc_tasks ADD CONSTRAINT agc_tasks_agent_config_check
    CHECK (flow = 'baseline' OR config_snapshot IS NOT NULL);

-- running 继续保留给基线任务，其余状态供三角色流程使用。
ALTER TABLE agc_tasks DROP CONSTRAINT agc_tasks_status_check;
ALTER TABLE agc_tasks ADD CONSTRAINT agc_tasks_status_check
    CHECK (status IN (
        'queued', 'running', 'triaging', 'needs_human', 'preparing', 'reproducing',
        'coding', 'testing', 'reviewing', 'publishing',
        'succeeded', 'change_opened', 'failed', 'cancelled'
    ));

-- 活动任务不再只限于排队和执行中；人工处理仍占用唯一键，终态可以重新创建。
DROP INDEX agc_tasks_active_identity_key;
CREATE UNIQUE INDEX agc_tasks_active_identity_key
    ON agc_tasks (instance, repository_id, issue_number)
    WHERE status NOT IN ('succeeded', 'failed', 'cancelled', 'change_opened');

-- 轮次记录一次从开发到评审的尝试；同一任务同时只能有一个活动轮次。
CREATE TABLE agc_task_rounds (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id BIGINT NOT NULL REFERENCES agc_tasks(id) ON DELETE CASCADE,
    round_number INTEGER NOT NULL CHECK (round_number > 0),
    trigger TEXT NOT NULL
        CHECK (trigger IN ('initial', 'test_failed', 'review_blocked', 'manual_retry')),
    status TEXT NOT NULL
        CHECK (status IN ('coding', 'testing', 'reviewing', 'succeeded', 'failed', 'cancelled')),
    base_sha TEXT NOT NULL CHECK (length(base_sha) > 0),
    candidate_sha TEXT,
    started_at TIMESTAMPTZ NOT NULL,
    finished_at TIMESTAMPTZ,
    error TEXT,
    CONSTRAINT agc_task_rounds_task_number_key UNIQUE (task_id, round_number),
    -- 供子表用 (round_id, task_id) 联合外键引用，防止把别的任务的轮次挂在当前任务上。
    CONSTRAINT agc_task_rounds_identity_key UNIQUE (id, task_id)
);

CREATE UNIQUE INDEX agc_task_rounds_active_key
    ON agc_task_rounds (task_id)
    WHERE status IN ('coding', 'testing', 'reviewing');

CREATE INDEX agc_task_rounds_task_idx
    ON agc_task_rounds (task_id, round_number DESC);

-- 每次判断、开发、评审调用单独记录；同一任务同一角色同时只能有一个运行中的调用。
CREATE TABLE agc_agent_runs (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id BIGINT NOT NULL REFERENCES agc_tasks(id) ON DELETE CASCADE,
    round_id BIGINT,
    role TEXT NOT NULL CHECK (role IN ('triage', 'development', 'review')),
    attempt INTEGER NOT NULL CHECK (attempt > 0),
    status TEXT NOT NULL CHECK (status IN (
        'running', 'succeeded', 'failed', 'timed_out', 'cancelled', 'invalid_output'
    )),
    provider TEXT,
    model TEXT NOT NULL CHECK (length(model) > 0),
    adapter TEXT,
    adapter_version TEXT,
    input_summary JSONB NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(input_summary) = 'object'),
    result JSONB
        CHECK (result IS NULL OR jsonb_typeof(result) = 'object'),
    usage JSONB NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(usage) = 'object'),
    cost_usd NUMERIC(12,6) CHECK (cost_usd IS NULL OR cost_usd >= 0),
    started_at TIMESTAMPTZ NOT NULL,
    finished_at TIMESTAMPTZ,
    error TEXT,
    CONSTRAINT agc_agent_runs_attempt_key UNIQUE (task_id, role, attempt),
    CONSTRAINT agc_agent_runs_round_role_check CHECK (
        (role = 'triage' AND round_id IS NULL)
        OR (role IN ('development', 'review') AND round_id IS NOT NULL)
    ),
    FOREIGN KEY (round_id, task_id) REFERENCES agc_task_rounds (id, task_id)
        ON DELETE CASCADE
);

CREATE UNIQUE INDEX agc_agent_runs_active_key
    ON agc_agent_runs (task_id, role)
    WHERE status = 'running';

CREATE INDEX agc_agent_runs_task_idx
    ON agc_agent_runs (task_id, started_at DESC);

-- 基线和候选检查分开记录；基线检查不挂轮次，候选检查必须挂当前轮次。
CREATE TABLE agc_task_checks (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id BIGINT NOT NULL REFERENCES agc_tasks(id) ON DELETE CASCADE,
    round_id BIGINT,
    scope TEXT NOT NULL CHECK (scope IN ('baseline', 'candidate')),
    kind TEXT NOT NULL CHECK (kind IN ('install', 'reproduce', 'verify')),
    sequence INTEGER NOT NULL CHECK (sequence > 0),
    command JSONB NOT NULL
        CHECK (jsonb_typeof(command) = 'array' AND jsonb_array_length(command) > 0),
    commit_sha TEXT NOT NULL CHECK (length(commit_sha) > 0),
    exit_code INTEGER,
    timed_out BOOLEAN NOT NULL DEFAULT false,
    log_path TEXT NOT NULL CHECK (length(log_path) > 0),
    started_at TIMESTAMPTZ NOT NULL,
    finished_at TIMESTAMPTZ,
    CONSTRAINT agc_task_checks_round_scope_check CHECK (
        (scope = 'baseline' AND round_id IS NULL)
        OR (scope = 'candidate' AND round_id IS NOT NULL)
    ),
    FOREIGN KEY (round_id, task_id) REFERENCES agc_task_rounds (id, task_id)
        ON DELETE CASCADE
);

CREATE UNIQUE INDEX agc_task_checks_identity_key
    ON agc_task_checks (task_id, COALESCE(round_id, 0), scope, kind, sequence);

CREATE INDEX agc_task_checks_task_idx
    ON agc_task_checks (task_id, started_at DESC);
