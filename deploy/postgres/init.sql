-- ══════════════════════════════════════════════════════════════
-- AIOps 平台初始化：pgvector + 业务表 + 审计表 + RAG 表
-- 在 docker-entrypoint-initdb.d 里以 aiops 用户执行
-- ══════════════════════════════════════════════════════════════

CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- ─────────────────────── 工单主表 ───────────────────────
CREATE TABLE IF NOT EXISTS incidents (
    id              TEXT PRIMARY KEY,                       -- inc_20261208_ab12cd
    fingerprint     TEXT        NOT NULL,                   -- Alertmanager fingerprint 或 chat:<sha1>
    source          TEXT        NOT NULL CHECK (source IN ('alert', 'chat', 'manual')),
    title           TEXT        NOT NULL,
    severity        TEXT        NOT NULL DEFAULT 'warning'
                    CHECK (severity IN ('info', 'warning', 'critical', 'fatal')),
    status          TEXT        NOT NULL DEFAULT 'running'
                    CHECK (status IN ('running', 'pending_approval', 'approved', 'rejected',
                                      'executing', 'resolved', 'rolled_back', 'failed', 'timeout')),
    intent          TEXT        CHECK (intent IN ('qa', 'diagnose')),
    alert_payload   JSONB       NOT NULL DEFAULT '{}'::jsonb,
    root_cause      TEXT,
    remediation_plan JSONB,
    risk_level      TEXT        CHECK (risk_level IN ('L0', 'L1', 'L2')),
    report_md       TEXT,
    kb_exported     BOOLEAN     NOT NULL DEFAULT FALSE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at     TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_incidents_created_at   ON incidents (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_incidents_fingerprint  ON incidents (fingerprint, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_incidents_status       ON incidents (status) WHERE status IN ('running', 'pending_approval', 'executing');
CREATE INDEX IF NOT EXISTS idx_incidents_title_trgm   ON incidents USING gin (title gin_trgm_ops);

-- ───────────────── 工具审计（全链路证据） ─────────────────
CREATE TABLE IF NOT EXISTS tool_audit_logs (
    id              BIGSERIAL PRIMARY KEY,
    incident_id     TEXT        NOT NULL REFERENCES incidents (id) ON DELETE CASCADE,
    step_no         INTEGER     NOT NULL DEFAULT 0,
    tool_name       TEXT        NOT NULL,
    risk_level      TEXT        NOT NULL DEFAULT 'L0' CHECK (risk_level IN ('L0', 'L1', 'L2')),
    args_json       JSONB       NOT NULL DEFAULT '{}'::jsonb,
    result_summary  TEXT,
    result_hash     TEXT,                                   -- sha256(完整结果)，用于回溯与去重
    duration_ms     INTEGER     NOT NULL DEFAULT 0,
    success         BOOLEAN     NOT NULL DEFAULT TRUE,
    error           TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_audit_incident  ON tool_audit_logs (incident_id, id);
CREATE INDEX IF NOT EXISTS idx_audit_tool_time ON tool_audit_logs (tool_name, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_created   ON tool_audit_logs (created_at DESC);

-- ───────────────── 变更 / 回滚记录 ─────────────────
CREATE TABLE IF NOT EXISTS remediation_actions (
    id              BIGSERIAL PRIMARY KEY,
    incident_id     TEXT        NOT NULL REFERENCES incidents (id) ON DELETE CASCADE,
    action_type     TEXT        NOT NULL,                   -- disable_channel / restore_channel / purge_logs ...
    risk_level      TEXT        NOT NULL CHECK (risk_level IN ('L1', 'L2')),
    -- {mode: "state"|"quarantine", payload: {...}}
    before_snapshot JSONB       NOT NULL DEFAULT '{}'::jsonb,
    after_state     JSONB,
    approval_status TEXT        NOT NULL DEFAULT 'auto'
                    CHECK (approval_status IN ('auto', 'pending', 'approved', 'rejected', 'timeout')),
    approver        TEXT,
    approved_at     TIMESTAMPTZ,
    verify_passed   BOOLEAN,
    verify_detail   JSONB,
    rolled_back     BOOLEAN     NOT NULL DEFAULT FALSE,
    rollback_at     TIMESTAMPTZ,
    rollback_error  TEXT,
    executed_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_remediation_incident ON remediation_actions (incident_id, id);
CREATE INDEX IF NOT EXISTS idx_remediation_exec     ON remediation_actions (executed_at DESC);

-- ─────────────────────── RAG 知识库 ───────────────────────
CREATE TABLE IF NOT EXISTS rag_documents (
    id          TEXT PRIMARY KEY,                            -- doc_<sha1 of source path>
    title       TEXT        NOT NULL,
    source_path TEXT        NOT NULL UNIQUE,
    category    TEXT        NOT NULL DEFAULT 'general',      -- newapi_sop / linux_network / postmortem
    service     TEXT,                                        -- new-api / nginx / host ...
    tags        TEXT[]      NOT NULL DEFAULT '{}',
    version     INTEGER     NOT NULL DEFAULT 1,
    content_sha TEXT        NOT NULL,                        -- 内容指纹，增量入库用
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_rag_docs_category ON rag_documents (category);

-- 注意：维度固定 1024（bge-m3）。换 embedding 模型必须 ALTER 或重建该表。
CREATE TABLE IF NOT EXISTS rag_chunks (
    id           TEXT PRIMARY KEY,                           -- chunk_<sha1>
    document_id  TEXT        NOT NULL REFERENCES rag_documents (id) ON DELETE CASCADE,
    heading_path TEXT        NOT NULL DEFAULT '',            -- "一级/二级/三级"
    ordinal      INTEGER     NOT NULL DEFAULT 0,
    content      TEXT        NOT NULL,
    error_codes  TEXT[]      NOT NULL DEFAULT '{}',          -- 从正文抽出的 401/429/524 ...
    -- 结构化元数据：service / category / error_code 等
    meta         JSONB       NOT NULL DEFAULT '{}'::jsonb,
    token_len    INTEGER     NOT NULL DEFAULT 0,
    embedding    vector(1024),
    tsv          tsvector,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_rag_chunks_doc      ON rag_chunks (document_id, ordinal);
CREATE INDEX IF NOT EXISTS idx_rag_chunks_tsv      ON rag_chunks USING gin (tsv);
CREATE INDEX IF NOT EXISTS idx_rag_chunks_codes    ON rag_chunks USING gin (error_codes);
CREATE INDEX IF NOT EXISTS idx_rag_chunks_meta     ON rag_chunks USING gin (meta);
-- HNSW：比 ivfflat 更适合小语料（不需要预训练聚类，增量插入友好）
CREATE INDEX IF NOT EXISTS idx_rag_chunks_vec
    ON rag_chunks USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);

-- tsv 自动维护
CREATE OR REPLACE FUNCTION rag_chunks_tsv_update() RETURNS trigger AS $$
BEGIN
    NEW.tsv := to_tsvector('simple', coalesce(NEW.heading_path, '') || ' ' || coalesce(NEW.content, ''));
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_rag_chunks_tsv ON rag_chunks;
CREATE TRIGGER trg_rag_chunks_tsv
    BEFORE INSERT OR UPDATE OF content, heading_path ON rag_chunks
    FOR EACH ROW EXECUTE FUNCTION rag_chunks_tsv_update();

-- ─────────────── 知识回流：工单 → 复盘草稿 ───────────────
CREATE TABLE IF NOT EXISTS kb_export_jobs (
    id          BIGSERIAL PRIMARY KEY,
    incident_id TEXT        NOT NULL REFERENCES incidents (id) ON DELETE CASCADE,
    status      TEXT        NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'running', 'done', 'failed')),
    doc_path    TEXT,
    error       TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ
);

-- ─────────────── 审批令牌（飞书签名 / 审批人映射） ───────────────
CREATE TABLE IF NOT EXISTS approvers (
    id          BIGSERIAL PRIMARY KEY,
    principal   TEXT        NOT NULL UNIQUE,                 -- 飞书 open_id / 控制台用户名
    display_name TEXT       NOT NULL,
    role        TEXT        NOT NULL DEFAULT 'operator'
                CHECK (role IN ('operator', 'approver', 'admin')),
    can_approve_l2 BOOLEAN  NOT NULL DEFAULT FALSE,
    active      BOOLEAN     NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 兜底：允许 L2 审批的第一批账号（生产请替换成真实 open_id）
INSERT INTO approvers (principal, display_name, role, can_approve_l2) VALUES
    ('console:admin', '控制台管理员', 'admin', TRUE)
ON CONFLICT (principal) DO NOTHING;

-- ─────────────────────── 视图 ───────────────────────
CREATE OR REPLACE VIEW v_incident_overview AS
SELECT i.id, i.title, i.severity, i.status, i.risk_level, i.intent,
       i.created_at, i.resolved_at,
       EXTRACT(EPOCH FROM (COALESCE(i.resolved_at, now()) - i.created_at))::int AS duration_sec,
       (SELECT count(*) FROM tool_audit_logs a WHERE a.incident_id = i.id)       AS tool_calls,
       (SELECT count(*) FROM remediation_actions r WHERE r.incident_id = i.id)   AS actions,
       (SELECT bool_or(r.rolled_back) FROM remediation_actions r WHERE r.incident_id = i.id) AS any_rollback
FROM incidents i;
