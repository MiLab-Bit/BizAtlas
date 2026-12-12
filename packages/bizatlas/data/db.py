from __future__ import annotations

import sqlite3
from pathlib import Path

from bizatlas.config import get_settings
from bizatlas.pipeline.schema import PIPELINE_SCHEMA
from bizatlas.tenancy.context import ANONYMOUS_ORG_ID, LEGACY_ORG_ID

SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  industry TEXT,
  stock_code TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS documents (
  id TEXT PRIMARY KEY,
  company_id TEXT NOT NULL,
  filename TEXT NOT NULL,
  path TEXT NOT NULL,
  status TEXT DEFAULT 'uploaded',
  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY(company_id) REFERENCES companies(id)
);

-- 企业级事件（失信被执行、破产重整、诉讼、股权冻结…）。
-- 事件类规则与 veto 依赖它；此前真实企业路径 events 恒空，等于这些规则永不触发。
CREATE TABLE IF NOT EXISTS company_events (
  id TEXT PRIMARY KEY,
  company_id TEXT NOT NULL,
  event TEXT NOT NULL,
  value INTEGER DEFAULT 1,
  source TEXT,
  as_of TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS document_chunks (
  id TEXT PRIMARY KEY,
  document_id TEXT NOT NULL,
  chunk_index INTEGER,
  content TEXT,
  page INTEGER,
  FOREIGN KEY(document_id) REFERENCES documents(id)
);

CREATE TABLE IF NOT EXISTS financial_statements (
  id TEXT PRIMARY KEY,
  company_id TEXT NOT NULL,
  period TEXT,
  statement_type TEXT,
  payload_json TEXT,
  FOREIGN KEY(company_id) REFERENCES companies(id)
);

CREATE TABLE IF NOT EXISTS financial_metrics (
  id TEXT PRIMARY KEY,
  company_id TEXT NOT NULL,
  name TEXT NOT NULL,
  value REAL,
  unit TEXT,
  tier TEXT,
  as_of TEXT,
  source_json TEXT,
  evidence_refs TEXT,
  FOREIGN KEY(company_id) REFERENCES companies(id)
);

CREATE TABLE IF NOT EXISTS entities_relations (
  id TEXT PRIMARY KEY,
  company_id TEXT NOT NULL,
  src TEXT,
  rel TEXT,
  dst TEXT,
  props_json TEXT,
  FOREIGN KEY(company_id) REFERENCES companies(id)
);

CREATE TABLE IF NOT EXISTS rules (
  id TEXT PRIMARY KEY,
  name TEXT,
  dimension TEXT,
  payload_json TEXT,
  version TEXT,
  status TEXT
);

CREATE TABLE IF NOT EXISTS rule_hits (
  id TEXT PRIMARY KEY,
  company_id TEXT NOT NULL,
  rule_id TEXT,
  payload_json TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS risk_scores (
  id TEXT PRIMARY KEY,
  company_id TEXT NOT NULL,
  grade TEXT,
  score REAL,
  payload_json TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS reports (
  id TEXT PRIMARY KEY,
  company_id TEXT NOT NULL,
  template_id TEXT,
  status TEXT,
  payload_json TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS alerts (
  id TEXT PRIMARY KEY,
  company_id TEXT,
  level TEXT,
  message TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS sources (
  id TEXT PRIMARY KEY,
  provider_id TEXT,
  company_key TEXT,
  tier TEXT,
  ok INTEGER,
  message TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS workflows (
  id TEXT PRIMARY KEY,
  template_id TEXT NOT NULL,
  company_id TEXT NOT NULL,
  stage TEXT NOT NULL,
  payload_json TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY(company_id) REFERENCES companies(id)
);

CREATE TABLE IF NOT EXISTS evidence (
  id TEXT PRIMARY KEY,
  company_id TEXT NOT NULL,
  evidence_id TEXT NOT NULL,
  source_type TEXT,
  doc_id TEXT,
  page INTEGER,
  bbox TEXT,
  doc_sha256 TEXT,
  content_snippet TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY(company_id) REFERENCES companies(id)
);

CREATE TABLE IF NOT EXISTS model_providers (
  id TEXT PRIMARY KEY,
  owner_id TEXT NOT NULL,
  slot TEXT NOT NULL DEFAULT 'text',
  name TEXT NOT NULL,
  provider TEXT NOT NULL,
  api_key_enc TEXT NOT NULL,
  base_url TEXT,
  model TEXT,
  status TEXT NOT NULL DEFAULT 'unverified',
  last_error TEXT,
  last_tested_at TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS orgs (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS org_members (
  org_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'member',
  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (org_id, user_id),
  FOREIGN KEY(org_id) REFERENCES orgs(id)
);

CREATE TABLE IF NOT EXISTS feedback_events (
  id TEXT PRIMARY KEY,
  report_id TEXT,
  company_id TEXT,
  analyst TEXT,
  action TEXT NOT NULL,
  decision TEXT,
  comment TEXT,
  latency_ms REAL,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);


"""


# 需要租户归属的业务表（rules / sources 是全局配置，不在此列）
TENANT_TABLES = (
    "companies",
    "documents",
    "document_chunks",
    "financial_statements",
    "financial_metrics",
    "entities_relations",
    "rule_hits",
    "risk_scores",
    "reports",
    "alerts",
    "workflows",
    "evidence",
    "feedback_events",
    "company_events",
    "pipeline_runs",
    "pipeline_batches",
    "pipeline_records",
    "pipeline_record_versions",
    "pipeline_quarantine",
    "pipeline_record_targets",
    "pipeline_checkpoints",
    "pipeline_entities",
    "pipeline_metric_history",
)


def resolve_db_backend(dsn: str | None = None) -> str:
    """返回当前数据库后端：'sqlite'（默认）或 'postgres'（DSN 以 postgresql:// 开头）。

    连接层抽象入口：部署到托管 PG 时填 bizatlas_db_dsn，但 SQLite→PG 的 DDL /
    数据迁移需在部署环境执行（两者语法不兼容），本函数仅做后端识别与分流。
    """
    dsn = dsn or get_settings().bizatlas_db_dsn
    if dsn and (dsn.startswith("postgresql://") or dsn.startswith("postgres://")):
        return "postgres"
    return "sqlite"


def get_connection(db_path: str | None = None) -> sqlite3.Connection:
    settings = get_settings()
    if resolve_db_backend() == "postgres":
        # PG 后端：需在部署环境安装 psycopg 并执行 SQLite→PG 迁移（DDL 不兼容）。
        raise NotImplementedError(
            "PostgreSQL 后端尚未启用：请在部署环境安装 psycopg 并提供迁移脚本"
        )
    path = Path(db_path or settings.bizatlas_db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15)
    conn.row_factory = sqlite3.Row
    # 并发：WAL 让「读不阻塞写」，busy_timeout 把锁冲突从立即报错改为等待。
    # 一致性：foreign_keys 在 SQLite 里默认关闭，必须逐连接打开；RAG 的案例索引
    # 现已先登记 documents 行（见 rag/simple.py），可以安全开启。
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _targets_primary_key_needs_run_id(conn: sqlite3.Connection) -> bool:
    """按真实主键列判断，而不是匹配建表 SQL 文本——列顺序或格式化变化都会让文本判断失效。"""
    table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pipeline_record_targets'"
    ).fetchone()
    if not table:
        return False
    for index in conn.execute("PRAGMA index_list('pipeline_record_targets')").fetchall():
        if index["origin"] != "pk":
            continue
        columns = [
            row["name"]
            for row in conn.execute(f"PRAGMA index_info('{index['name']}')").fetchall()
        ]
        return "run_id" not in columns
    return False


_TARGETS_INDEXES = {
    # 索引名 → 期望列。`CREATE INDEX IF NOT EXISTS` 不会升级已有索引的列，
    # 旧库会一直留着老定义，所以按真实列比对，不符就重建。
    "idx_pipeline_targets_run": ("org_id", "run_id", "target_table", "target_key"),
    "idx_pipeline_targets_key": ("org_id", "target_table", "target_key", "created_at"),
}


def _targets_index_columns(conn: sqlite3.Connection, name: str) -> tuple[str, ...] | None:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (name,)
    ).fetchone()
    if not exists:
        return None
    return tuple(
        row["name"] for row in conn.execute(f"PRAGMA index_info('{name}')").fetchall()
    )


def _ensure_targets_indexes(conn: sqlite3.Connection) -> None:
    """台账索引升级到「能支撑按 (表, 键) 找最后写入者」的形态。

    缺 (org_id, target_table, target_key) 前缀时，核验的 join 会为每个目标键
    做一次全表扫（50 万行台账 291 秒），补上后同查询 0.01 秒。
    """
    for name, columns in _TARGETS_INDEXES.items():
        if _targets_index_columns(conn, name) == columns:
            continue
        conn.execute(f"DROP INDEX IF EXISTS {name}")
        conn.execute(
            f"CREATE INDEX {name} ON pipeline_record_targets({', '.join(columns)})"
        )


def init_db(db_path: str | None = None) -> Path:
    settings = get_settings()
    path = Path(db_path or settings.bizatlas_db_path)
    conn = get_connection(str(path))
    try:
        conn.executescript(SCHEMA)
        conn.executescript(PIPELINE_SCHEMA)
        # 轻量迁移：CREATE TABLE IF NOT EXISTS 不会改动旧表结构，
        # 新增列用 ALTER 补（列已存在时静默跳过）。
        try:
            conn.execute("ALTER TABLE financial_metrics ADD COLUMN evidence_refs TEXT")
        except sqlite3.OperationalError:
            pass
        # 指标可信度：原先读路径写死 0.95，等于对所有来源统一「高可信」；改为如实落库。
        try:
            conn.execute("ALTER TABLE financial_metrics ADD COLUMN confidence REAL")
        except sqlite3.OperationalError:
            pass
        # 上市公司股票代码：实时数据源据此取财报指标（企业客户可不填）。
        try:
            conn.execute("ALTER TABLE companies ADD COLUMN stock_code TEXT")
        except sqlite3.OperationalError:
            pass
        # 双模型槽位：已存在的 model_providers 表补齐 slot 列（默认 'text'）
        try:
            conn.execute("ALTER TABLE model_providers ADD COLUMN slot TEXT NOT NULL DEFAULT 'text'")
        except sqlite3.OperationalError:
            pass
        # B-RCF v2.0.0 风控融合层字段（向后兼容：列已存在则静默跳过）
        for col_sql in (
            "ALTER TABLE risk_scores ADD COLUMN master_scale TEXT",
            "ALTER TABLE risk_scores ADD COLUMN pd REAL",
            "ALTER TABLE risk_scores ADD COLUMN reason_codes_json TEXT",
        ):
            try:
                conn.execute(col_sql)
            except sqlite3.OperationalError:
                pass
        # 目标台账主键补 run_id：旧表只按 (record_id,target_table,target_key) 去重，
        # 后续运行更新同一记录时写入被忽略，target 永远挂在第一次的 run 下，
        # 新运行核验就拿不到自己写过的行。主键变更只能重建表。
        if _targets_primary_key_needs_run_id(conn):
            # 表重建期间关外键：历史库可能留有孤儿 target 行（旧版写入未必开外键），
            # 照搬数据比重建失败更可取；索引在重建后单独补回。
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.executescript(
                """
                ALTER TABLE pipeline_record_targets RENAME TO pipeline_record_targets_legacy;
                CREATE TABLE pipeline_record_targets (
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
                INSERT INTO pipeline_record_targets
                  (record_id, org_id, target_table, target_key, run_id, batch_id, created_at)
                SELECT record_id, org_id, target_table, target_key, run_id, batch_id, created_at
                FROM pipeline_record_targets_legacy;
                DROP TABLE pipeline_record_targets_legacy;
                CREATE INDEX IF NOT EXISTS idx_pipeline_targets_run
                  ON pipeline_record_targets(org_id, run_id, target_table, target_key);
                """
            )
            conn.execute("PRAGMA foreign_keys=ON")
        _ensure_targets_indexes(conn)
        # —— 多租户：业务表补 org_id（存量行落 org-legacy，后续按需转组织）——
        for table in TENANT_TABLES:
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN org_id TEXT")
            except sqlite3.OperationalError:
                pass
            conn.execute(
                f"UPDATE {table} SET org_id = ? WHERE org_id IS NULL", (LEGACY_ORG_ID,)
            )
            conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{table}_org ON {table}(org_id)"
            )
        conn.execute(
            "INSERT OR IGNORE INTO orgs (id, name, created_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
            (LEGACY_ORG_ID, "历史数据（迁移前）"),
        )
        conn.execute(
            "INSERT OR IGNORE INTO orgs (id, name, created_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
            (ANONYMOUS_ORG_ID, "演示组织"),
        )
        conn.commit()
    finally:
        conn.close()
    # 身份基础设施表（邮箱用户系统）：幂等，独立迁移入口。
    from bizatlas.identity.schema import init_identity_db

    init_identity_db(str(path))
    return path
