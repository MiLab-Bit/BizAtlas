"""管道表的幂等 DDL；由现有 init_db 在同一 SQLite 中执行。"""

PIPELINE_SCHEMA = """
CREATE TABLE IF NOT EXISTS pipeline_runs (
  id TEXT PRIMARY KEY,
  org_id TEXT NOT NULL,
  source_id TEXT NOT NULL,
  record_type TEXT NOT NULL,
  mode TEXT NOT NULL,
  status TEXT NOT NULL,
  idempotency_key TEXT,
  request_hash TEXT NOT NULL,
  request_json TEXT NOT NULL,
  next_cursor TEXT,
  watermark TEXT,
  stream_done INTEGER NOT NULL DEFAULT 0,
  read_count INTEGER NOT NULL DEFAULT 0,
  success_count INTEGER NOT NULL DEFAULT 0,
  failed_count INTEGER NOT NULL DEFAULT 0,
  duplicate_count INTEGER NOT NULL DEFAULT 0,
  quarantined_count INTEGER NOT NULL DEFAULT 0,
  inserted_count INTEGER NOT NULL DEFAULT 0,
  updated_count INTEGER NOT NULL DEFAULT 0,
  stale_count INTEGER NOT NULL DEFAULT 0,
  warning_count INTEGER NOT NULL DEFAULT 0,
  batch_count INTEGER NOT NULL DEFAULT 0,
  error_code TEXT,
  error_message TEXT,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  duration_ms REAL NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_pipeline_runs_idempotency
  ON pipeline_runs(org_id, source_id, record_type, idempotency_key)
  WHERE idempotency_key IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_pipeline_one_running
  ON pipeline_runs(org_id, source_id, record_type)
  WHERE status = 'running';
CREATE INDEX IF NOT EXISTS idx_pipeline_runs_org_started
  ON pipeline_runs(org_id, started_at DESC);

CREATE TABLE IF NOT EXISTS pipeline_batches (
  id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  org_id TEXT NOT NULL,
  source_id TEXT NOT NULL,
  sequence INTEGER NOT NULL,
  cursor_before TEXT,
  cursor_after TEXT,
  status TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  read_count INTEGER NOT NULL DEFAULT 0,
  success_count INTEGER NOT NULL DEFAULT 0,
  failed_count INTEGER NOT NULL DEFAULT 0,
  duplicate_count INTEGER NOT NULL DEFAULT 0,
  quarantined_count INTEGER NOT NULL DEFAULT 0,
  inserted_count INTEGER NOT NULL DEFAULT 0,
  updated_count INTEGER NOT NULL DEFAULT 0,
  stale_count INTEGER NOT NULL DEFAULT 0,
  warning_count INTEGER NOT NULL DEFAULT 0,
  error_code TEXT,
  error_message TEXT,
  error_history_json TEXT NOT NULL DEFAULT '[]',
  started_at TEXT NOT NULL,
  finished_at TEXT,
  duration_ms REAL NOT NULL DEFAULT 0,
  FOREIGN KEY(run_id) REFERENCES pipeline_runs(id),
  UNIQUE(run_id, sequence)
);
CREATE INDEX IF NOT EXISTS idx_pipeline_batches_org_status
  ON pipeline_batches(org_id, status, started_at DESC);

CREATE TABLE IF NOT EXISTS pipeline_records (
  id TEXT PRIMARY KEY,
  org_id TEXT NOT NULL,
  source_id TEXT NOT NULL,
  record_type TEXT NOT NULL,
  external_key TEXT NOT NULL,
  company_key TEXT,
  company_id TEXT,
  observed_at TEXT,
  fingerprint TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  raw_json TEXT NOT NULL,
  warnings_json TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'active',
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  last_run_id TEXT NOT NULL,
  UNIQUE(org_id, source_id, record_type, external_key)
);
CREATE INDEX IF NOT EXISTS idx_pipeline_records_company
  ON pipeline_records(org_id, company_id, record_type);
CREATE INDEX IF NOT EXISTS idx_pipeline_records_source
  ON pipeline_records(org_id, source_id, record_type);

CREATE TABLE IF NOT EXISTS pipeline_record_versions (
  id TEXT PRIMARY KEY,
  record_id TEXT NOT NULL,
  org_id TEXT NOT NULL,
  run_id TEXT NOT NULL,
  batch_id TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  observed_at TEXT,
  payload_json TEXT NOT NULL,
  raw_json TEXT NOT NULL,
  is_stale INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  FOREIGN KEY(record_id) REFERENCES pipeline_records(id),
  UNIQUE(record_id, fingerprint)
);
CREATE INDEX IF NOT EXISTS idx_pipeline_versions_run
  ON pipeline_record_versions(org_id, run_id);

CREATE TABLE IF NOT EXISTS pipeline_quarantine (
  id TEXT PRIMARY KEY,
  org_id TEXT NOT NULL,
  source_id TEXT NOT NULL,
  record_type TEXT NOT NULL,
  external_key TEXT,
  company_key TEXT,
  raw_fingerprint TEXT NOT NULL,
  raw_json TEXT NOT NULL,
  normalized_json TEXT,
  errors_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'quarantined',
  attempts INTEGER NOT NULL DEFAULT 1,
  first_run_id TEXT NOT NULL,
  last_run_id TEXT NOT NULL,
  first_batch_id TEXT NOT NULL,
  last_batch_id TEXT NOT NULL,
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  resolved_at TEXT,
  resolved_run_id TEXT,
  resolution_note TEXT
);
CREATE INDEX IF NOT EXISTS idx_pipeline_quarantine_status
  ON pipeline_quarantine(org_id, status, last_seen_at DESC);
CREATE INDEX IF NOT EXISTS idx_pipeline_quarantine_run
  ON pipeline_quarantine(org_id, last_run_id);

CREATE TABLE IF NOT EXISTS pipeline_record_targets (
  record_id TEXT NOT NULL,
  org_id TEXT NOT NULL,
  target_table TEXT NOT NULL,
  target_key TEXT NOT NULL,
  run_id TEXT NOT NULL,
  batch_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(record_id, target_table, target_key, run_id),
  FOREIGN KEY(record_id) REFERENCES pipeline_records(id)
);
CREATE INDEX IF NOT EXISTS idx_pipeline_targets_run
  ON pipeline_record_targets(org_id, run_id, target_table, target_key);
-- 核验要问「这个目标最后一次是谁写的」：按 (表, 键) 找历史必须走索引，
-- 否则每个目标键退化成一次全表扫（50 万行台账 291s）。
CREATE INDEX IF NOT EXISTS idx_pipeline_targets_key
  ON pipeline_record_targets(org_id, target_table, target_key, created_at);

CREATE TABLE IF NOT EXISTS pipeline_checkpoints (
  org_id TEXT NOT NULL,
  source_id TEXT NOT NULL,
  record_type TEXT NOT NULL,
  cursor TEXT,
  watermark TEXT,
  filter_start TEXT,
  filter_end TEXT,
  last_run_id TEXT NOT NULL,
  last_success_at TEXT NOT NULL,
  version INTEGER NOT NULL DEFAULT 1,
  state_json TEXT NOT NULL DEFAULT '{}',
  PRIMARY KEY(org_id, source_id, record_type)
);

CREATE TABLE IF NOT EXISTS pipeline_entities (
  org_id TEXT NOT NULL,
  entity_key TEXT NOT NULL,
  company_id TEXT NOT NULL,
  display_name TEXT NOT NULL,
  credit_code TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY(org_id, entity_key),
  FOREIGN KEY(company_id) REFERENCES companies(id)
);
CREATE INDEX IF NOT EXISTS idx_pipeline_entities_company
  ON pipeline_entities(org_id, company_id);

-- 指标按「企业 + 指标名」覆盖写入，前一个值否则永久消失：留一份带运行归属的版本，
-- 才能回答「上一版是多少、哪次运行改的」。只在值或报告期真的变化时追加。
CREATE TABLE IF NOT EXISTS pipeline_metric_history (
  id TEXT PRIMARY KEY,
  org_id TEXT NOT NULL,
  metric_id TEXT NOT NULL,
  company_id TEXT NOT NULL,
  name TEXT NOT NULL,
  value REAL,
  unit TEXT,
  as_of TEXT,
  run_id TEXT NOT NULL,
  record_id TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pipeline_metric_history_metric
  ON pipeline_metric_history(org_id, metric_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_pipeline_metric_history_company
  ON pipeline_metric_history(org_id, company_id, name, created_at DESC);
"""
