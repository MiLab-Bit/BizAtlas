# BizAtlas 多源异构增量数据管道

本文对应可运行实现：`packages/bizatlas/pipeline/`、`scripts/sync_pipeline.py` 和
`scripts/verify_pipeline.py`。仓库内的 `demo_alpha` / `demo_beta` 是**离线样例数据**，
不是对真实供应商可用性的声明。

## 1. 快速验证

要求 Python 3.11+，先按 `requirements.txt` 安装依赖。无需网络、商业 Key 或 LLM：

```bash
cd /path/to/BizAtlas
python scripts/verify_pipeline.py
```

脚本使用独立的 `data/pipeline_verification.sqlite`，不读取或写入 `.env` 指向的业务库。
它会真实执行并断言：

- 两类异构源全量同步，21 条输入中 15 条写入、2 条重复、4 条隔离；
- 元/万元/亿元和百分比转换后的值确实存在于 `companies`、`financial_metrics`、
  `entities_relations`；
- 固定幂等键重放不增加目标行；
- 一个源不可用时，另一个源仍完成同步；
- 第二页失败后从 checkpoint 恢复，不重读已提交的第一页；
- 范围重同步不改变增量 checkpoint；
- 接入企业可以被现有风险分析和报告功能消费。

成功时输出 `"ok": true` 和逐项 `checks`。重复执行同一命令也可重入；报告生成本身是
新的业务动作，因此每次验证会生成一条新的报告记录，这不属于管道重复写入。

### 独立同步 CLI

全局参数放在子命令之前：

```bash
# 首次全量；指定批次键，重复提交同一命令直接返回原任务
python scripts/sync_pipeline.py --org org-anonymous sync \
  --mode full --idempotency-key init-20261212 --verify

# 后续增量（没有 checkpoint 的首次 incremental 自动执行全量）
python scripts/sync_pipeline.py --org org-anonymous sync \
  --mode incremental --idempotency-key daily-20261213

# 指定源/数据类型
python scripts/sync_pipeline.py sync --source demo_beta \
  --record-type financial --mode incremental

# 按“源更新时间”重同步；起止均包含，日期形式的 end 覆盖整天
python scripts/sync_pipeline.py sync --source demo_alpha --record-type financial \
  --mode range --start 2025-01-01 --end 2025-12-31 \
  --idempotency-key repair-2025-window

# 状态、任务、失败批次、隔离区与标准化结果
python scripts/sync_pipeline.py --org org-anonymous status
python scripts/sync_pipeline.py --org org-anonymous runs --limit 20
python scripts/sync_pipeline.py --org org-anonymous show RUN_ID
python scripts/sync_pipeline.py --org org-anonymous quarantine
python scripts/sync_pipeline.py --org org-anonymous records --source demo_alpha

# 断点恢复、修复映射后重试、核验真实目标行
python scripts/sync_pipeline.py --org org-anonymous sync --resume-run-id RUN_ID
python scripts/sync_pipeline.py --org org-anonymous retry QUARANTINE_ID
python scripts/sync_pipeline.py --org org-anonymous verify RUN_ID
```

默认数据库使用 `BIZATLAS_DB_PATH`，默认组织为 `org-legacy`。可用全局 `--db`、`--org`、
`--config` 覆盖。若要通过 API 查看同一批演示数据，CLI 与 API 必须使用同一数据库和
组织；本地匿名 API 的组织是 `org-anonymous`。

退出码：`0` 执行完成（允许存在已记录的隔离项）；`1` 有源读取失败或目标核验失败；
`2` 配置/参数错误；`3` 使用 `--require-clean` 时有失败/隔离，或隔离重试仍未通过。

## 2. 架构与现有业务契约

```text
JSON / CSV / HTTP JSON
        │  page / offset / opaque cursor
        ▼
SourceConnector.read_page(PageRequest) -> Page
        │  有界重试、退避、SSRF 防护、格式检查
        ▼
RecordNormalizer -> NormalizedRecord + QualityIssue
        │  字段别名、长/宽表、类型、单位、空值、枚举、跨字段约束
        ▼
每页一个事务；每条记录一个 SAVEPOINT
        ├── pipeline_records / versions：标准化当前值与不可变版本
        ├── pipeline_quarantine：原始载荷、错误、状态、重试历史
        ├── companies / financial_metrics：现有企业、风险、报告直接读取
        └── entities_relations：现有担保/关联图谱读取
        │
        └── 页提交后同时更新 batch、run、checkpoint、目标行映射
```

- 保留原 `/v1/companies/{id}/sync-metrics`、供应商注册、上传和风险接口的签名与响应结构。
- `financial_metrics` 按企业+指标更新当前投影，不调用 `replace_metrics()`，因此不会清空
  上传资料或其他来源留下的不同指标。
- 财务/经营记录带有报告期；较旧期间不会覆盖较新期间的当前指标，但原始版本仍保留。
- `repo.load_metrics()` 现在会还原数据库中的 `as_of`，供风险分析保留真实报告期。
- 无 fixture 时，图谱会优先读取已入库的 `entities_relations`；无关联记录时仍返回原空图谱。

管道运行配置独立于原 `content/providers/registry.yaml`，避免把本地样例注册成真实外部
服务。接入真实供应商时，还应按仓库合规流程更新供应商注册与 `content/compliance/statement.yaml`。

## 3. 统一数据与标准化规则

数据类型为 `company`、`financial`、`operation`、`relation`。

| 类型 | 统一结构中的关键字段 |
| --- | --- |
| company | `external_id/name/credit_code/stock_code/legal_person/status/registered_capital/established_on/industry/...` |
| financial | `company/period/report_type/metrics[]/updated_at` |
| operation | `company/period/metrics[]/updated_at` |
| relation | `source/target/relation_type/amount/ratio/start_date/end_date/updated_at` |

`metrics[]` 统一为 `{name, value, unit}`：金额为 `CNY` 元，比率为小数 `ratio`，计数为
`count`。例如 `2.5亿元 → 250000000 CNY`、`42% → 0.42 ratio`。百分比指标不会与流动
比率、利息保障倍数混用换算规则。

支持：

- 常见中英文/camelCase/snake_case 别名，以及每个源的 `field_map` 覆盖；
- 财务宽表和 `{metric_name, metric_value, unit}` 长表；
- ISO、`YYYYMMDD`、中文日期、秒/毫秒 epoch；输出时间为 UTC ISO；
- `""/"-"/"N/A"/"null"/"暂无"/"未知"` 等空值，以及源级扩展空值；
- 经营状态、报告类型、关联关系枚举，以及源级 `enums` 覆盖；
- 元、万元、亿元、百分比、小数和计数；非人民币金额没有显式汇率时拒绝入库；
- 必填字段、有限数值、整数、日期、代码格式、指标范围、同页主键冲突、资产/负债非负、
  关联起止日期等检查。

可确定的修复会留下 warning，例如不带单位且明显为百分数的值。无法安全确定的值不会
变成 0：缺指标、未知枚举、未知单位、非法类型、跨字段冲突都进入隔离区。无法解析更新
时间的记录也不会被增量过滤层静默丢弃。

## 4. 增量、幂等和恢复语义

### Checkpoint 与高水位

checkpoint 键为 `(org_id, source_id, record_type)`，保存下一页游标、watermark、本次
过滤范围、最后任务和版本。页的业务写入、版本、目标映射、统计和 checkpoint 在同一事务
提交。失败页不会推进游标；空增量页也保留原 watermark。

增量查询采用**包含 watermark 的重叠窗口**，同一更新时间边界上的记录不会漏掉；重复读取
由稳定外部键和内容指纹去重。上游 HTTP 接口应使用稳定排序/游标，最好按
`(updated_at, id)` 排序。文件 offset 分页适用于不可变导出；文件会在分页期间变化时请重新
导出后执行 `full`，不要依赖变化文件的 offset 做增量。

### 重复与版本

- 同一外部键+同一指纹：只增加 `duplicate_count`，不新增当前记录、版本或业务行。
- 同一外部键+新内容：保留版本并更新当前记录；较新 `updated_at` 才更新当前值。
- 较旧 `updated_at`：保留历史版本并增加 `stale_count`，不回退较新的当前值。
- 同页同键但内容不同：整组隔离，避免由记录顺序决定最终值。
- 外部键优先使用上游稳定记录 ID；无 ID 时按企业、期间、报告类型或关联端点确定性生成。

`idempotency_key` 在批量执行时按源和记录类型派生。相同键、相同模式/范围返回原任务并带
`idempotent_replay=true`；相同键用于不同范围会冲突。checkpoint 的变化不会把合法重放
误判为不同请求。每个数据流最多一个新任务处于 running，防止不同批次并发覆盖 checkpoint。
若旧任务的 checkpoint 已被较新任务推进，不允许再恢复旧任务。

### 状态与统计口径

任务状态：`running`、`succeeded`、`failed`、`failed_partial`。批次另有 `interrupted`，
表示进程中断后由恢复任务接替。存在隔离记录时任务为 `failed_partial`，而不是把部分成功
伪装为全成功。

- `read_count`：从源读取的记录数；失败的页请求无法知道记录数，记为 0 并写批次错误。
- `success_count = inserted_count + updated_count`：实际接受的新版本并更新当前值的记录数。
- `duplicate_count`：内容重复或相同隔离载荷再次出现的次数。
- `failed_count`：因单条质量/实体解析失败而隔离的记录数，不用它表示 HTTP 请求次数。
- `quarantined_count`：本次进入隔离处理的记录数；隔离表按内容指纹去重，不反复插相同行。
- `stale_count`：保留版本但拒绝回退当前值的旧记录数。
- `error_code/error_message/error_history`：定位页读取、格式变化、数据库批次失败的原因。
- `duration_ms`：任务和批次处理耗时；`attempts` 包含最终成功/失败的请求尝试。

### 故障处理

- 超时、连接错误、408/425/429/5xx：有限次数指数退避+jitter；429 支持秒数 `Retry-After`。
- 其他 4xx、配置错误、鉴权失败、非法 JSON、响应结构漂移：不盲目重试。
- 重复/循环游标和 `max_pages`：停止该数据流，避免死循环。
- 单条数据失败：回滚该条 SAVEPOINT 并隔离，同页其他记录继续。
- 数据库级批次失败：整页回滚，checkpoint 不动，可重试/恢复。
- 进程中断：遗留 running 状态可由 `--resume-run-id` 接管，原批次标记 `interrupted`。
- 一个源失败：其 run/batch 记录失败，其他源继续；CLI 最终用非零码提示存在源错误。

隔离记录保存 `quarantined/resolved` 状态、原始 JSON、标准化中间结果、错误、首次/最近
任务与批次、attempts 和解决时间。修改源映射后执行 retry；失败仍在隔离区，成功才标记
`resolved`。没有“静默删除隔离数据”的接口。

## 5. HTTP API

所有接口使用现有 `Envelope`，同步写操作要求 `DATA_WRITE`，查询要求 `ANALYZE`；组织由
认证中间件确定，客户端不能传 `org_id` 跨租户查询。

| 方法与路径 | 用途 |
| --- | --- |
| `POST /v1/pipeline/sync` | 全量、增量、范围同步；传 `resume_run_id` 恢复 |
| `GET /v1/pipeline/sources` | 数据源状态、各流统计、checkpoint、开放隔离数 |
| `GET /v1/pipeline/runs` | 按源/类型/状态筛选任务 |
| `GET /v1/pipeline/runs/{run_id}` | 任务及批次、游标、错误和重试历史 |
| `GET /v1/pipeline/runs/{run_id}/verify` | 实际查询 canonical 记录和业务目标行 |
| `GET /v1/pipeline/records` | 查询标准化当前记录 |
| `GET /v1/pipeline/quarantine` | 查询隔离载荷与原因 |
| `POST /v1/pipeline/quarantine/{id}/retry` | 按当前映射重试隔离记录 |

同步请求示例：

```json
{
  "source_id": "demo_alpha",
  "record_type": "financial",
  "mode": "incremental",
  "idempotency_key": "finance-hourly-20261212T10",
  "batch_size": 100,
  "max_attempts": 3
}
```

范围模式使用 `start/end`；恢复模式使用 `resume_run_id`。源不可用、格式错误等会作为持久化
任务结果返回，HTTP 200 不代表全部干净：请检查 `data.summary.ok`、run 状态和批次错误。
样例中存在故意隔离的数据时，顶层 `ok=false`，`error_count` 仍可为 0，因为源读取没有失败。

### 目标核验核对到什么程度

`/verify` 不只数行数，按三层核对，任一层不通过即 `verified=false`：

1. **记录层**：本运行涉及的 canonical 记录都还在 `pipeline_records` 中。
2. **目标行层**：`pipeline_record_targets` 里的每个业务行都真实存在。
3. **值层**：库内 `financial_metrics` 的名称、数值、报告期与写入时的载荷一致；`entities_relations`
   的 `src`/`dst` 与载荷一致。

指标按「企业 + 指标名」upsert，同一目标行会被不同报告期或后续运行覆盖，所以值层只在
**本运行是最后一次写入者**时生效：同一目标键被后续运行写过，计入 `superseded_targets` 而不判失败；
同一次运行内多条记录写同一目标行时，库内值只要与其中任一条相符即通过。

## 6. 数据源配置

默认 `content/pipeline/sources.yaml`，可用 `BIZATLAS_PIPELINE_CONFIG` 覆盖。文件路径相对
配置文件目录。数据类型键固定为 `company/financial/operation/relation`。

### JSON / CSV 文件

```yaml
sources:
  - id: vendor_export
    name: 供应商离线导出
    adapter: json_file          # 或 csv_file
    enabled: true
    path: exports/vendor.json  # csv_file 时在 dataset.path 指定各 CSV
    batch_size: 200
    max_attempts: 3
    backoff_seconds: 0.25
    max_backoff_seconds: 8
    null_values: ["未获取"]
    units: {money: yuan, ratio: ratio}
    enums:
      status: {OPEN: active, CLOSED: cancelled}
      relation_type: {GUARANTEED_BY: guarantee}
    field_map:
      company:
        name: enterprise.displayName
        credit_code: enterprise.uscc
    updated_fields: [changedAt]
    datasets:
      company: {}
      financial: {}
      operation: {}
      relation: {}
```

JSON 支持根列表、数据集键对应列表、`records/items/results/data` 包装，以及显式
`pages: [{records: [...]}, ...]`。CSV 使用 UTF-8/UTF-8 BOM 和标准表头。

### XML 文件

```yaml
sources:
  - id: registry_xml
    name: 工商 XML 交付
    adapter: xml_file
    path: exports/registry.xml
```

XML 按 JSON 同构读入：子元素成为字段，同名子元素成为数组，属性并入字段，命名空间前缀剥掉。
`<records><record>…</record></records>`、`<data><financial><item>…</item></financial></data>`
两种常见形态都能直接读，分节文档按 `record_type` 选节。文本原样保留，类型转换与合法性校验
仍由标准化环节负责，和 CSV 一样。

记录型文档走流式读取：逐条解析、逐条交付，读完即从树上摘掉，内存不随文件变大
（35 MB / 20 万条快照：首屏 12 ms、常驻增量约 1 MB；整份读入时代价是 2.7 s、峰值 +240 MB）。
翻页游标是「过滤后第几条」，同一次运行内复用打开的流，顺序翻页几乎零成本；恢复任务时
会重扫到该位置。同一页被重试时原样重放，不推进流。

结构不是单一记录列表的文档（多节混排且 `record_type` 对不上）退回整份解析，
这类文件超过 `XMLFileConnector.FULL_PARSE_LIMIT`（64 MB）会直接报错，提示转成 JSONL/CSV 分文件。

### 真实 HTTP JSON

```yaml
sources:
  - id: vendor_api
    name: 已授权供应商 API
    adapter: http_json
    enabled: true
    base_url: https://api.vendor.example
    timeout_seconds: 12
    batch_size: 100
    max_attempts: 3
    backoff_seconds: 0.5
    max_backoff_seconds: 10
    headers_env:
      Authorization: VENDOR_API_AUTHORIZATION
    field_map:
      financial:
        period: report.endDate
    datasets:
      company:
        path: /v2/companies
        records_path: data.items
        pagination: cursor
        cursor_param: cursor
        next_cursor_path: meta.next
        page_size_param: limit
        since_param: updatedSince
        until_param: updatedUntil
        watermark_path: meta.watermark
      financial:
        path: /v2/financials
        records_path: data.items
        pagination: page
        page_param: page
        page_size_param: pageSize
        total_path: meta.total
```

也支持 `pagination: offset`（`offset_param`）和 `has_more_path`。`records_path` 等路径使用
点号取值。dataset 会继承源级 options，并可覆盖同名项。

敏感请求头只能通过 `headers_env` 从环境变量读取，禁止把 token 写入 YAML 或静态 headers。
默认执行 SSRF 校验、禁止重定向；私有网段仅在完全自托管且明确设置
`BIZATLAS_ALLOW_PRIVATE_OUTBOUND=true` 时允许。真实源需要授权、限流和合规审查。

## 7. 存储、监控与调度

`init_db()` 幂等创建/迁移以下同库表，无需独立数据库服务：

- `pipeline_runs` / `pipeline_batches`：任务状态、游标、计数、耗时和错误；
- `pipeline_checkpoints`：增量位置；
- `pipeline_record_targets`：每次运行写过的业务行各记一行（主键含 `run_id`）。同一行
  被多次运行覆盖时，核验按 `created_at` 取最后一次写入者，只有本运行是最后写入者才比对值。
  台账随运行累积，核验只查本运行涉及的目标键，不做全表扫描——这依赖
  `(org_id, target_table, target_key, created_at)` 索引，缺了会退化成「每个目标键全表扫一次」
  （50 万行台账 291 秒，补上后 0.01 秒）。调整保留策略前先看 `docs/PIPELINE_SCALE.md`。
- `pipeline_metric_history`：指标版本留痕。`financial_metrics` 按「企业 + 指标名」覆盖写，
  覆盖后旧值就没了；这里按运行留一版（值、报告期、`run_id`、`record_id`），只在值或报告期
  真的变化时追加，重复同步不会灌水。`PipelineStore.metric_history(org_id, company_id, name)`
  读最近若干版。
- `pipeline_records` / `pipeline_record_versions`：当前标准记录与版本证据；
- `pipeline_quarantine`：待处理/已解决隔离记录；
- `pipeline_record_targets`：标准记录到真实业务行的核验映射；
- `pipeline_entities`：跨源企业别名与 BizAtlas 企业 ID 映射。

可通过 cron、systemd timer 或现有 Temporal 调度层周期调用 CLI。调度器应为每个计划窗口
提供稳定的 `idempotency_key`，失败重试同一窗口复用该键；进程崩溃后用返回的 run ID 恢复。
本实现不强制启动一个常驻调度进程。

### 部署边界

当前项目的数据库后端是 SQLite，PostgreSQL 在原项目中仍未启用。唯一约束、单活动任务和
事务以**同一个 SQLite 数据库**为边界，不声称提供跨多个数据库/多副本的分布式锁。
生产多副本调度需由外部编排保证同一数据流单实例执行，或先实现 PostgreSQL 迁移与锁。
HTTP 的增量有效性还取决于供应商稳定排序和更新时间语义；没有更新时间的数据会被安全地
重复读取并去重，但不能减少上游读取量。

## 8. 测试与门禁

```bash
pytest -q tests/test_pipeline_normalization.py tests/test_pipeline_connectors.py \
  tests/test_pipeline_sync.py tests/test_pipeline_registry.py tests/test_pipeline_api.py
pytest --cov=bizatlas --cov-fail-under=75 -q
ruff check packages/bizatlas/pipeline apps/api/app/routers/pipeline.py
```

测试全部离线：HTTP 使用 `httpx.MockTransport`，故障由测试连接器注入，目标核验查询真实
临时 SQLite。覆盖字段适配、单位/空值/枚举、三类分页、重试、幂等、部分成功、重复冲突、
断点恢复、单源隔离、范围重同步、旧版本防回退、目标行删除报警、RBAC 和跨租户不可见。
