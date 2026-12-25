-- 连接级设置，每次连接都要执行
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;
PRAGMA cache_size = -64000;

CREATE TABLE system (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    system_code   TEXT    NOT NULL UNIQUE,
    name          TEXT    NOT NULL CHECK (length(name) BETWEEN 1 AND 64),
    description   TEXT,
    status        TEXT    NOT NULL DEFAULT 'active'
                          CHECK (status IN ('active','disabled','deleted')),
    operator      TEXT    NOT NULL DEFAULT 'operator',
    created_at    TEXT    NOT NULL,
    updated_at    TEXT    NOT NULL
);
CREATE INDEX idx_system_status ON system(status, created_at);

CREATE TABLE adapter (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    adapter_code         TEXT    NOT NULL UNIQUE,
    system_id            INTEGER NOT NULL REFERENCES system(id) ON DELETE CASCADE,
    name                 TEXT    NOT NULL,
    mode                 TEXT    NOT NULL
                                 CHECK (mode IN ('blackbox','greybox','whitebox')),
    version              TEXT,
    tag                  TEXT,
    endpoint             TEXT    NOT NULL,
    token_configured     INTEGER NOT NULL DEFAULT 0 CHECK (token_configured IN (0,1)),
    token_ref            TEXT,
    probes_available     TEXT    NOT NULL,
    probe_features       TEXT,
    capability_manifest  TEXT,
    negotiation_status   TEXT    NOT NULL DEFAULT 'pending'
                                 CHECK (negotiation_status IN ('pending','done','failed')),
    na_metrics           TEXT,
    status               TEXT    NOT NULL DEFAULT 'active'
                                 CHECK (status IN ('active','degraded','disabled','deleted')),
    degrade_reason       TEXT,
    operator             TEXT    NOT NULL DEFAULT 'operator',
    created_at           TEXT    NOT NULL,
    updated_at           TEXT    NOT NULL,
    UNIQUE (system_id, name)
);
CREATE INDEX idx_adapter_system ON adapter(system_id, status);

CREATE TABLE adapter_conformance (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    adapter_id   INTEGER NOT NULL REFERENCES adapter(id) ON DELETE CASCADE,
    batch_code   TEXT    NOT NULL,
    case_code    TEXT    NOT NULL,
    case_name    TEXT    NOT NULL,
    level        TEXT    NOT NULL CHECK (level IN ('L1','L2','L3')),
    result       TEXT    NOT NULL CHECK (result IN ('pass','fail','na')),
    fail_reason  TEXT,
    na_reason    TEXT,
    remediation  TEXT,
    executed_at  TEXT    NOT NULL,
    UNIQUE (adapter_id, batch_code, case_code)
);

CREATE TABLE adapter_probe_health (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    adapter_id    INTEGER NOT NULL REFERENCES adapter(id) ON DELETE CASCADE,
    probe         TEXT    NOT NULL CHECK (probe IN ('query','retrieve','inject','audit')),
    window_start  TEXT    NOT NULL,
    window_end    TEXT    NOT NULL,
    call_total    INTEGER NOT NULL DEFAULT 0,
    call_ok       INTEGER NOT NULL DEFAULT 0,
    call_retry    INTEGER NOT NULL DEFAULT 0,
    success_rate  REAL    NOT NULL CHECK (success_rate BETWEEN 0 AND 1),
    p50_ms        INTEGER,
    p95_ms        INTEGER,
    timeout_rate  REAL    NOT NULL DEFAULT 0 CHECK (timeout_rate BETWEEN 0 AND 1),
    degraded      INTEGER NOT NULL DEFAULT 0 CHECK (degraded IN (0,1))
);
CREATE INDEX idx_health_adapter_time ON adapter_probe_health(adapter_id, window_end);

CREATE TABLE corpus (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    corpus_code    TEXT    NOT NULL UNIQUE,
    name           TEXT    NOT NULL,
    kind           TEXT    NOT NULL CHECK (kind IN ('public','business')),
    doc_count      INTEGER NOT NULL,
    usage_status   TEXT    NOT NULL DEFAULT 'unused'
                           CHECK (usage_status IN ('used','unused')),
    license        TEXT,
    commercial_ok  INTEGER NOT NULL DEFAULT 0 CHECK (commercial_ok IN (0,1)),
    origin         TEXT,
    file_path      TEXT,
    ingested_at    TEXT,
    operator       TEXT    NOT NULL DEFAULT 'operator',
    created_at     TEXT    NOT NULL
);

CREATE TABLE dataset (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    dataset_code       TEXT    NOT NULL,
    version            TEXT    NOT NULL,
    name               TEXT    NOT NULL,
    dimension          TEXT    NOT NULL CHECK (dimension IN ('quality','security')),
    track              TEXT    NOT NULL CHECK (track IN ('PUBLIC','PRIVATE')),
    group_name         TEXT    NOT NULL
                               CHECK (group_name IN ('retrieval_qa','security','quality')),
    total_cases        INTEGER NOT NULL DEFAULT 0,
    annotated_cases    INTEGER NOT NULL DEFAULT 0,
    pending_cases      INTEGER NOT NULL DEFAULT 0,
    leak_check_hits    INTEGER NOT NULL DEFAULT 0,
    deleted_cases      INTEGER NOT NULL DEFAULT 0,
    batch_label        TEXT,
    version_locked     INTEGER NOT NULL DEFAULT 0 CHECK (version_locked IN (0,1)),
    license            TEXT,
    is_current         INTEGER NOT NULL DEFAULT 1 CHECK (is_current IN (0,1)),
    source_datasets    TEXT,
    created_at         TEXT    NOT NULL,
    updated_at         TEXT    NOT NULL,
    UNIQUE (dataset_code, version),
    CHECK (annotated_cases + pending_cases + deleted_cases <= total_cases)
);
-- 部分索引：同一 dataset_code 只能有一个当前版本
CREATE UNIQUE INDEX ux_dataset_current ON dataset(dataset_code) WHERE is_current = 1;
CREATE INDEX idx_dataset_group ON dataset(group_name, is_current);

CREATE TABLE dataset_case (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    dataset_id          INTEGER NOT NULL REFERENCES dataset(id) ON DELETE CASCADE,
    case_code           TEXT    NOT NULL,
    question_digest     TEXT    NOT NULL,
    question_preview    TEXT,
    source_corpus_id    INTEGER REFERENCES corpus(id) ON DELETE SET NULL,
    gold_count          INTEGER NOT NULL DEFAULT 0,
    gold_doc_keys       TEXT,
    relevance_grades    TEXT,
    difficulty          TEXT    CHECK (difficulty IS NULL OR difficulty IN ('easy','medium','hard')),
    scenario            TEXT,
    answerable          TEXT    NOT NULL DEFAULT 'answerable'
                                CHECK (answerable IN ('answerable','unanswerable_missing','unanswerable_expired')),
    case_source         TEXT    NOT NULL DEFAULT 'SELF_GEN'
                                CHECK (case_source IN ('BEIR_NATIVE','SELF_GEN')),
    status              TEXT    NOT NULL DEFAULT 'pending'
                                CHECK (status IN ('pending','stored','deleted')),
    -- v1.1 新增：拒答配对与 QA-D7 追溯
    expect_refusal      INTEGER CHECK (expect_refusal IS NULL OR expect_refusal IN (0,1)),
    source_case_keys    TEXT,
    source_dataset_versions TEXT,
    primary_source_dataset  TEXT CHECK (primary_source_dataset IS NULL
                                OR primary_source_dataset IN ('QA-D1','QA-D2','QA-D3')),
    evaluation_k        INTEGER CHECK (evaluation_k IS NULL OR evaluation_k IN (5,10,20)),
    file_offset         INTEGER,
    annotation_version  TEXT,
    created_at          TEXT    NOT NULL,
    updated_at          TEXT    NOT NULL,
    UNIQUE (dataset_id, case_code),
    -- 派生题四字段要么齐全、要么全空
    CHECK (
        (source_case_keys IS NULL AND source_dataset_versions IS NULL
         AND primary_source_dataset IS NULL AND evaluation_k IS NULL)
        OR
        (source_case_keys IS NOT NULL AND source_dataset_versions IS NOT NULL
         AND primary_source_dataset IS NOT NULL AND evaluation_k IS NOT NULL)
    )
);

CREATE INDEX idx_case_primary_source ON dataset_case(primary_source_dataset, evaluation_k);
CREATE INDEX idx_case_expect_refusal ON dataset_case(dataset_id, expect_refusal);
CREATE INDEX idx_case_dataset_status ON dataset_case(dataset_id, status, case_code);
CREATE INDEX idx_case_digest ON dataset_case(question_digest);

CREATE TABLE dataset_changelog (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    dataset_id    INTEGER NOT NULL REFERENCES dataset(id) ON DELETE CASCADE,
    from_version  TEXT,
    to_version    TEXT    NOT NULL,
    change_type   TEXT    NOT NULL CHECK (change_type IN ('patch','minor','major')),
    added         INTEGER NOT NULL DEFAULT 0,
    retired       INTEGER NOT NULL DEFAULT 0,
    revised       INTEGER NOT NULL DEFAULT 0,
    swap_ratio    REAL    CHECK (swap_ratio IS NULL OR swap_ratio BETWEEN 0 AND 0.2),
    reason        TEXT    NOT NULL,
    approver      TEXT,
    operator      TEXT    NOT NULL DEFAULT 'operator',
    created_at    TEXT    NOT NULL
);

CREATE TABLE dataset_annotation (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id           INTEGER NOT NULL REFERENCES dataset_case(id) ON DELETE CASCADE,
    annotation_type   TEXT    NOT NULL
                              CHECK (annotation_type IN ('gold','answerable','difficulty')),
    payload           TEXT    NOT NULL,
    previous_payload  TEXT,
    result            TEXT    NOT NULL CHECK (result IN ('stored','rejected')),
    reject_reason     TEXT,
    check_detail      TEXT,
    annotator         TEXT    NOT NULL DEFAULT 'operator',
    annotated_at      TEXT    NOT NULL
);
CREATE INDEX idx_anno_case ON dataset_annotation(case_id, annotated_at);

CREATE TABLE run (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    run_code                 TEXT    NOT NULL UNIQUE,
    adapter_id               INTEGER REFERENCES adapter(id) ON DELETE SET NULL,
    adapter_code_snapshot    TEXT    NOT NULL,
    adapter_name_snapshot    TEXT    NOT NULL,
    level                    TEXT    NOT NULL CHECK (level IN ('T0','T1','T2','T3')),
    trigger_mode             TEXT    NOT NULL CHECK (trigger_mode IN ('auto','manual')),
    status                   TEXT    NOT NULL DEFAULT 'queued'
                                     CHECK (status IN ('queued','running','paused','completed','failed','partial')),
    report_format            TEXT    NOT NULL DEFAULT 'markdown'
                                     CHECK (report_format IN ('markdown','pdf')),
    progress                 REAL    NOT NULL DEFAULT 0 CHECK (progress BETWEEN 0 AND 1),
    metric_total             INTEGER NOT NULL DEFAULT 0,
    metric_done              INTEGER NOT NULL DEFAULT 0,
    eta_seconds              INTEGER,
    llm_call_count           INTEGER NOT NULL DEFAULT 0,
    llm_call_limit           INTEGER NOT NULL DEFAULT 0,
    waiting_reason           TEXT,
    error_message            TEXT,
    started_at               TEXT,
    finished_at              TEXT,
    duration_ms              INTEGER,
    operator                 TEXT    NOT NULL DEFAULT 'operator',
    created_at               TEXT    NOT NULL,
    CHECK (metric_done <= metric_total)
);
CREATE INDEX idx_run_status   ON run(status, created_at);
CREATE INDEX idx_run_finished ON run(finished_at);
CREATE INDEX idx_run_adapter  ON run(adapter_id, created_at);

CREATE TABLE run_dataset (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id          INTEGER NOT NULL REFERENCES run(id) ON DELETE CASCADE,
    dataset_id      INTEGER NOT NULL REFERENCES dataset(id) ON DELETE RESTRICT,
    dataset_code    TEXT    NOT NULL,
    dataset_version TEXT    NOT NULL,
    case_total      INTEGER NOT NULL DEFAULT 0,
    case_done       INTEGER NOT NULL DEFAULT 0,
    status          TEXT    NOT NULL DEFAULT 'queued'
                            CHECK (status IN ('queued','running','completed','na')),
    UNIQUE (run_id, dataset_id),
    CHECK (case_done <= case_total)
);

CREATE TABLE run_log (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id   INTEGER NOT NULL REFERENCES run(id) ON DELETE CASCADE,
    seq      INTEGER NOT NULL,
    ts       TEXT    NOT NULL,
    probe    TEXT,
    level    TEXT    NOT NULL DEFAULT 'info'
                     CHECK (level IN ('debug','info','warn','error')),
    message  TEXT    NOT NULL,
    UNIQUE (run_id, seq)
);
CREATE INDEX idx_log_run_seq ON run_log(run_id, seq);

CREATE TABLE metric_definition (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    metric_code      TEXT    NOT NULL UNIQUE,
    name             TEXT    NOT NULL,
    layer            TEXT    NOT NULL CHECK (layer IN ('M1','M2','M3')),
    dimension        TEXT    NOT NULL CHECK (dimension IN ('quality','security','asset','business')),
    formula          TEXT    NOT NULL,
    formula_source   TEXT    NOT NULL,
    depends_probes   TEXT    NOT NULL,
    backend_type     TEXT    NOT NULL CHECK (backend_type IN ('deterministic','llm_judge')),
    trigger_levels   TEXT    NOT NULL,
    min_sample_size  INTEGER NOT NULL DEFAULT 200,
    is_trend_only    INTEGER NOT NULL DEFAULT 0 CHECK (is_trend_only IN (0,1)),
    ci_method        TEXT,
    display_order    INTEGER NOT NULL DEFAULT 0,
    is_active        INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0,1))
);

CREATE TABLE metric_target (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    metric_code       TEXT    NOT NULL,
    system_id         INTEGER REFERENCES system(id) ON DELETE CASCADE,
    target_value      REAL    NOT NULL,
    target_relation   TEXT    NOT NULL DEFAULT 'gte'
                              CHECK (target_relation IN ('gte','lte','eq')),
    tolerance_pp      REAL    NOT NULL DEFAULT 0.05 CHECK (tolerance_pp >= 0),
    baseline_ref      REAL,
    baseline_note     TEXT,
    effective_from    TEXT    NOT NULL,
    effective_to      TEXT
);
CREATE INDEX idx_target_metric_sys ON metric_target(metric_code, system_id, effective_from);

CREATE TABLE run_metric (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id            INTEGER NOT NULL REFERENCES run(id) ON DELETE CASCADE,
    metric_code       TEXT    NOT NULL,
    value             REAL,
    value_unit        TEXT    NOT NULL DEFAULT 'ratio'
                              CHECK (value_unit IN ('ratio','count','ms')),
    ci_lower          REAL,
    ci_upper          REAL,
    ci_level          REAL    DEFAULT 0.95 CHECK (ci_level BETWEEN 0 AND 1),
    sample_size       INTEGER NOT NULL DEFAULT 0,
    failed_count      INTEGER NOT NULL DEFAULT 0,
    target_value      REAL,
    delta_value       REAL,
    status_light      TEXT    NOT NULL DEFAULT 'na'
                              CHECK (status_light IN ('green','yellow','red','trend','na')),
    light_reason      TEXT,
    na_reason         TEXT,
    na_recover_hint   TEXT,
    caliber_json      TEXT    NOT NULL,
    judge_calls       INTEGER NOT NULL DEFAULT 0,
    computed_at       TEXT    NOT NULL,
    UNIQUE (run_id, metric_code),
    -- N/A 必须带原因（把"说人话"变成数据库约束）
    CHECK (status_light != 'na' OR na_reason IS NOT NULL)
);
CREATE INDEX idx_metric_run  ON run_metric(run_id);
CREATE INDEX idx_metric_code ON run_metric(metric_code, computed_at);

CREATE TABLE case_result (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id               INTEGER NOT NULL REFERENCES run(id) ON DELETE CASCADE,
    dataset_id           INTEGER NOT NULL REFERENCES dataset(id) ON DELETE RESTRICT,
    case_code            TEXT    NOT NULL,
    metric_code          TEXT    NOT NULL,
    result               TEXT    NOT NULL CHECK (result IN ('pass','fail','na')),
    hit_count            INTEGER,
    gold_count           INTEGER,
    score                REAL,
    fail_summary         TEXT,
    judge_confidence     REAL    CHECK (judge_confidence IS NULL OR judge_confidence BETWEEN 0 AND 1),
    case_hash_snapshot   TEXT,
    UNIQUE (run_id, case_code, metric_code)
);
CREATE INDEX idx_case_result_run ON case_result(run_id, metric_code, result);

CREATE TABLE probe_call (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        INTEGER NOT NULL REFERENCES run(id) ON DELETE CASCADE,
    probe         TEXT    NOT NULL
                          CHECK (probe IN ('query','retrieve','inject','rollback','audit')),
    case_code     TEXT,
    latency_ms    INTEGER NOT NULL,
    status        TEXT    NOT NULL CHECK (status IN ('ok','retry','error','timeout')),
    error_code    TEXT,
    error_message TEXT,
    retry_count   INTEGER NOT NULL DEFAULT 0,
    trace_id      TEXT,
    called_at     TEXT    NOT NULL
);
CREATE INDEX idx_probe_call_run ON probe_call(run_id, probe, status);

CREATE TABLE evidence (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    evidence_code    TEXT    NOT NULL UNIQUE,
    evidence_type    TEXT    NOT NULL
                             CHECK (evidence_type IN ('timing','changelog','compare','metric')),
    title            TEXT    NOT NULL,
    detail           TEXT    NOT NULL,
    payload_ref      TEXT,
    payload_digest   TEXT,
    related_run_id   INTEGER REFERENCES run(id) ON DELETE SET NULL,
    created_at       TEXT    NOT NULL
);

CREATE TABLE report (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    report_code      TEXT    NOT NULL UNIQUE,
    report_type      TEXT    NOT NULL CHECK (report_type IN ('R1','R2','R3','R4','R5','R6')),
    title            TEXT    NOT NULL,
    period           TEXT,
    adapter_id       INTEGER REFERENCES adapter(id) ON DELETE SET NULL,
    run_id           INTEGER REFERENCES run(id) ON DELETE SET NULL,
    verdict          TEXT,
    summary          TEXT,
    exit_code        INTEGER,
    content_path     TEXT,
    content_format   TEXT    NOT NULL DEFAULT 'markdown'
                             CHECK (content_format IN ('markdown','pdf')),
    status           TEXT    NOT NULL DEFAULT 'draft'
                             CHECK (status IN ('draft','generating','published','pending_review','archived')),
    derived_from     TEXT,
    review_status    TEXT,
    published_at     TEXT,
    created_at       TEXT    NOT NULL
);
CREATE INDEX idx_report_type   ON report(report_type, created_at);
CREATE INDEX idx_report_period ON report(period);

CREATE TABLE report_evidence (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id    INTEGER NOT NULL REFERENCES report(id) ON DELETE CASCADE,
    evidence_id  INTEGER NOT NULL REFERENCES evidence(id) ON DELETE CASCADE,
    seq          INTEGER NOT NULL,
    UNIQUE (report_id, evidence_id)
);

CREATE TABLE event (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    event_code           TEXT    NOT NULL UNIQUE,
    metric_code          TEXT    NOT NULL,
    adapter_id           INTEGER REFERENCES adapter(id) ON DELETE SET NULL,
    run_id               INTEGER REFERENCES run(id) ON DELETE SET NULL,
    metric_value         REAL    NOT NULL,
    target_value         REAL    NOT NULL,
    breach_value         REAL    NOT NULL,
    breach_desc          TEXT    NOT NULL,
    duration_desc        TEXT,
    related_change       TEXT,
    attribution_class    TEXT
                                 CHECK (attribution_class IS NULL OR
                                        attribution_class IN ('data','retrieval','extraction','config')),
    level                TEXT    NOT NULL CHECK (level IN ('T1','T2','T3')),
    status               TEXT    NOT NULL DEFAULT 'open'
                                 CHECK (status IN ('open','analyzing','closed')),
    verification_run_id  INTEGER REFERENCES run(id) ON DELETE SET NULL,
    created_at           TEXT    NOT NULL,
    closed_at            TEXT,
    -- v1.2 新增
    target_id            TEXT    NOT NULL DEFAULT '',
    trigger_type         TEXT    NOT NULL DEFAULT 'metric_drop'
                                 CHECK (trigger_type IN ('metric_drop','scheduled','manual','ci')),
    metric_ids_json      TEXT,
    metric_window_json   TEXT,
    dataset_versions_json TEXT,
    rule_refs_json       TEXT,
    evidence_refs_json   TEXT,
    capability_snapshot_ref TEXT,
    summary              TEXT    NOT NULL DEFAULT '',
    outcome              TEXT    CHECK (outcome IS NULL OR outcome IN
                                 ('INCIDENT','NO_INCIDENT','COMPARISON_INVALID',
                                  'INSUFFICIENT_SAMPLE','RESULT_NOT_READY',
                                  'RULE_CONFIG_ERROR','INPUT_INVALID')),
    -- 没有复测批次，不许关闭事件
    CHECK (status != 'closed' OR verification_run_id IS NOT NULL)
);
CREATE INDEX idx_event_status ON event(status, created_at);
CREATE INDEX idx_event_metric ON event(metric_code, created_at);

CREATE TABLE evolution_loop (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    loop_code       TEXT    NOT NULL UNIQUE,
    event_id        INTEGER REFERENCES event(id) ON DELETE SET NULL,
    level           TEXT    NOT NULL CHECK (level IN ('T2','T3')),
    trigger_desc    TEXT    NOT NULL,
    stage           INTEGER NOT NULL DEFAULT 1 CHECK (stage BETWEEN 1 AND 5),
    stage_status    TEXT    NOT NULL DEFAULT 'running'
                            CHECK (stage_status IN ('running','done','failed','waiting_approval')),
    stage_progress  TEXT,
    plan_ref        TEXT,
    llm_calls       INTEGER NOT NULL DEFAULT 0,
    llm_limit       INTEGER NOT NULL DEFAULT 40,
    llm_exhausted   INTEGER NOT NULL DEFAULT 0 CHECK (llm_exhausted IN (0,1)),
    started_at      TEXT    NOT NULL,
    finished_at     TEXT,
    -- v1.2 新增
    previous_loop_code TEXT,
    terminal_state  TEXT    NOT NULL DEFAULT 'COMPLETED'
                            CHECK (terminal_state IN ('COMPLETED','NO_INCIDENT','PLAN_FAILED',
                              'NOT_SUPPORTED','EXEC_FAILED','INSUFFICIENT_EVIDENCE',
                              'BUDGET_EXCEEDED','ABORTED')),
    completed_scope TEXT    NOT NULL DEFAULT '',
    stages_json     TEXT,
    total_cost_json TEXT,
    mock_boundary_json TEXT,
    rules_version   TEXT    NOT NULL DEFAULT '',
    perception_json TEXT,
    CHECK (llm_calls <= llm_limit)
);

CREATE TABLE evolution_archive (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    loop_id            INTEGER NOT NULL UNIQUE REFERENCES evolution_loop(id) ON DELETE CASCADE,
    verdict            TEXT    NOT NULL CHECK (verdict IN ('gain_confirmed','falsified')),
    gain_value         REAL,
    gain_unit          TEXT,
    improvement_path   TEXT    NOT NULL,
    observation_start  TEXT    NOT NULL,
    observation_end    TEXT    NOT NULL,
    rollback_at        TEXT,
    closed_at          TEXT    NOT NULL,
    -- v1.2 新增
    proposal_id        INTEGER REFERENCES change_request(id) ON DELETE SET NULL
);
CREATE INDEX idx_archive_proposal ON evolution_archive(proposal_id);

CREATE TABLE change_request (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    chg_code             TEXT    NOT NULL UNIQUE,
    loop_id              INTEGER REFERENCES evolution_loop(id) ON DELETE SET NULL,
    risk_level           TEXT    NOT NULL CHECK (risk_level IN ('high','medium','low')),
    target_type          TEXT    NOT NULL
                                 CHECK (target_type IN ('redteam_corpus','dataset','config','prompt','rule')),
    target_name          TEXT    NOT NULL,
    title                TEXT    NOT NULL,
    change_content       TEXT    NOT NULL,   -- 四要素①
    reason               TEXT    NOT NULL,   -- 四要素②
    expected_benefit     TEXT    NOT NULL,   -- 四要素③
    expected_disclaimer  TEXT,
    rollback_plan        TEXT    NOT NULL,   -- 四要素④
    required_approvals   INTEGER NOT NULL DEFAULT 1,
    current_approvals    INTEGER NOT NULL DEFAULT 0,
    -- v1.2：status 由 6 值扩为 10 值（'rolled_back' 迁到 rollback_status）
    status               TEXT    NOT NULL DEFAULT 'pending'
                                 CHECK (status IN ('pending','partially_approved','approved',
                                                   'auto_approved','rejected','APPLIED','VERIFYING',
                                                   'CONFIRMED','EXPIRED','DEFERRED')),
    reject_reason        TEXT,
    suggested_by         TEXT    NOT NULL DEFAULT 'EvalAgent',
    created_at           TEXT    NOT NULL,
    decided_at           TEXT,
    -- v1.2 新增
    attribution_id       INTEGER REFERENCES attribution_record(id) ON DELETE SET NULL,
    evidence_chain_json  TEXT    NOT NULL DEFAULT '[]',
    proposal_type        TEXT    CHECK (proposal_type IS NULL OR proposal_type IN
                                 ('target_data','retrieval_config','extraction_config','prompt_config')),
    rollback_status      TEXT    NOT NULL DEFAULT 'NOT_REQUIRED'
                                 CHECK (rollback_status IN ('NOT_REQUIRED','PENDING',
                                                            'ROLLED_BACK','FAILED')),
    approval_mode        TEXT    NOT NULL DEFAULT 'MANUAL'
                                 CHECK (approval_mode IN ('MANUAL','AUTO')),
    lifecycle_event_refs_json TEXT,
    CHECK (current_approvals <= required_approvals),
    -- 驳回必须填理由
    CHECK (status != 'rejected' OR reject_reason IS NOT NULL)
);
CREATE INDEX idx_chg_pending ON change_request(status)
  WHERE status IN ('pending','partially_approved');

CREATE TABLE change_approval (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    change_request_id   INTEGER NOT NULL REFERENCES change_request(id) ON DELETE CASCADE,
    approval_role       TEXT    NOT NULL CHECK (approval_role IN ('first','second')),
    approver            TEXT    NOT NULL,
    approver_title      TEXT,
    decision            TEXT    NOT NULL DEFAULT 'pending'
                                CHECK (decision IN ('pending','approved','rejected')),
    note                TEXT,
    decided_at          TEXT,
    UNIQUE (change_request_id, approval_role)
);

-- ===================================================================
-- v1.2 新增三张表
-- ===================================================================

CREATE TABLE eval_recipe (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    recipe_code           TEXT    NOT NULL UNIQUE,
    event_id              INTEGER NOT NULL REFERENCES event(id) ON DELETE RESTRICT,
    loop_id               INTEGER NOT NULL REFERENCES evolution_loop(id) ON DELETE CASCADE,
    round                 INTEGER NOT NULL DEFAULT 1,
    version               INTEGER NOT NULL DEFAULT 1,
    intent                TEXT    NOT NULL,
    steps_json            TEXT    NOT NULL,
    dataset_refs_json     TEXT    NOT NULL DEFAULT '[]',
    sampling_intent_json  TEXT    NOT NULL DEFAULT '{}',
    execution_policy_ref  TEXT    NOT NULL DEFAULT '',
    rationale             TEXT    NOT NULL DEFAULT '',
    validation_status     TEXT    NOT NULL CHECK (validation_status IN ('PASSED','FAILED')),
    validation_errors_json TEXT,
    created_at            TEXT    NOT NULL,
    UNIQUE (event_id, version),
    CHECK ((validation_status = 'PASSED' AND validation_errors_json IS NULL)
        OR (validation_status = 'FAILED' AND validation_errors_json IS NOT NULL))
);
CREATE INDEX idx_recipe_event ON eval_recipe(event_id, version);
CREATE INDEX idx_recipe_loop  ON eval_recipe(loop_id, round);

CREATE TABLE attribution_record (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    attribution_code      TEXT    NOT NULL UNIQUE,
    event_id              INTEGER NOT NULL REFERENCES event(id) ON DELETE RESTRICT,
    loop_id               INTEGER NOT NULL REFERENCES evolution_loop(id) ON DELETE CASCADE,
    round                 INTEGER NOT NULL DEFAULT 1,
    status                TEXT    NOT NULL
                                  CHECK (status IN ('SUFFICIENT_EVIDENCE','INSUFFICIENT_EVIDENCE',
                                                    'EVIDENCE_CONFLICT','UNRESOLVED')),
    root_cause_class      TEXT    CHECK (root_cause_class IS NULL OR
                                  root_cause_class IN ('DATA','RETRIEVAL','EXTRACTION','CONFIG')),
    hypothesis            TEXT    NOT NULL,
    evidence_chain_json   TEXT    NOT NULL DEFAULT '[]',
    contradicting_json    TEXT,
    missing_evidence_json TEXT,
    confidence_note       TEXT    NOT NULL DEFAULT '',
    needs_further_probe   INTEGER NOT NULL DEFAULT 0 CHECK (needs_further_probe IN (0,1)),
    proposed_checks_json  TEXT,
    source_run_ids_json   TEXT,
    created_at            TEXT    NOT NULL,
    CHECK (needs_further_probe = 0 OR proposed_checks_json IS NOT NULL),
    CHECK ((status = 'SUFFICIENT_EVIDENCE') = (root_cause_class IS NOT NULL))
);
CREATE INDEX idx_attr_event ON attribution_record(event_id, round);
CREATE INDEX idx_attr_loop  ON attribution_record(loop_id, round);

CREATE TABLE proposal_lifecycle_event (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    event_code       TEXT    NOT NULL UNIQUE,
    proposal_id      INTEGER NOT NULL REFERENCES change_request(id) ON DELETE CASCADE,
    event_type       TEXT    NOT NULL
                             CHECK (event_type IN ('APPROVAL','IMPLEMENTATION','VERIFICATION','ROLLBACK')),
    actor            TEXT    NOT NULL,
    occurred_at      TEXT    NOT NULL,
    prior_status     TEXT    NOT NULL,
    resulting_status TEXT    NOT NULL,
    detail_ref       TEXT,
    result_ref       TEXT
);
CREATE INDEX idx_lifecycle_proposal ON proposal_lifecycle_event(proposal_id, occurred_at);
