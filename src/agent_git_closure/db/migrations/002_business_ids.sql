-- 先移除依赖联合主键的外键，待业务唯一约束建立后恢复；不级联删除其他对象。
ALTER TABLE agc_issues DROP CONSTRAINT agc_issues_instance_repository_id_fkey;
ALTER TABLE agc_deliveries DROP CONSTRAINT agc_deliveries_instance_repository_id_issue_number_fkey;
ALTER TABLE agc_issue_sync_state DROP CONSTRAINT agc_issue_sync_state_instance_repository_id_fkey;

-- 已有行由 identity 序列分配 ID，原有业务字段继续负责唯一性和去重。
ALTER TABLE agc_repositories
    DROP CONSTRAINT agc_repositories_pkey,
    ADD COLUMN id BIGINT GENERATED ALWAYS AS IDENTITY,
    ADD CONSTRAINT agc_repositories_pkey PRIMARY KEY (id),
    ADD CONSTRAINT agc_repositories_identity_key UNIQUE (instance, repository_id);

ALTER TABLE agc_issues
    DROP CONSTRAINT agc_issues_pkey,
    ADD COLUMN id BIGINT GENERATED ALWAYS AS IDENTITY,
    ADD CONSTRAINT agc_issues_pkey PRIMARY KEY (id),
    ADD CONSTRAINT agc_issues_identity_key UNIQUE (instance, repository_id, number);

ALTER TABLE agc_deliveries
    DROP CONSTRAINT agc_deliveries_pkey,
    ADD COLUMN id BIGINT GENERATED ALWAYS AS IDENTITY,
    ADD CONSTRAINT agc_deliveries_pkey PRIMARY KEY (id),
    ADD CONSTRAINT agc_deliveries_identity_key UNIQUE (instance, delivery_id);

ALTER TABLE agc_issue_sync_state
    DROP CONSTRAINT agc_issue_sync_state_pkey,
    ADD COLUMN id BIGINT GENERATED ALWAYS AS IDENTITY,
    ADD CONSTRAINT agc_issue_sync_state_pkey PRIMARY KEY (id),
    ADD CONSTRAINT agc_issue_sync_state_identity_key UNIQUE (instance, repository_id);

ALTER TABLE agc_issues
    ADD CONSTRAINT agc_issues_instance_repository_id_fkey
    FOREIGN KEY (instance, repository_id)
    REFERENCES agc_repositories (instance, repository_id);

-- 投递与快照共用事务，保留先写投递、后写快照的提交顺序。
ALTER TABLE agc_deliveries
    ADD CONSTRAINT agc_deliveries_instance_repository_id_issue_number_fkey
    FOREIGN KEY (instance, repository_id, issue_number)
    REFERENCES agc_issues (instance, repository_id, number)
    DEFERRABLE INITIALLY DEFERRED;

ALTER TABLE agc_issue_sync_state
    ADD CONSTRAINT agc_issue_sync_state_instance_repository_id_fkey
    FOREIGN KEY (instance, repository_id)
    REFERENCES agc_repositories (instance, repository_id);
