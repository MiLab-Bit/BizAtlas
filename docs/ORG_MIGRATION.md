# 多租户（Org）上线与数据迁移说明

## 模型

- 一人一组织：注册即建 `org-<public_id>`，用户为 `owner`。单人尽调/研判流程照常跑通，不需要先建团队。
- 业务表统一带 `org_id`（13 张：companies / reports / workflows / documents / financial_metrics /
  risk_scores / api_keys / analyze_runs / audit_logs 等，见 `packages/bizatlas/data/db.py` 的 `TENANT_TABLES`）。
- 归属由当前租户决定：请求由 `TenantContextMiddleware` 解析主体后 `set_tenant(...)`；
  Temporal Activity 由 `tenant_scope(payload.org_id)` 声明；离线脚本用 `tenant_scope(...)`。
  没有租户上下文时 repo **直接抛 `TenantContextMissing`**，不退化成全表查询。

## 迁移（幂等）

`init_db()` 启动时执行：

1. 建 `orgs` / `org_members`；
2. 对 `TENANT_TABLES` 中缺列的表 `ALTER TABLE ... ADD COLUMN org_id`；
3. 存量行回填 `org-legacy`；
4. 建 `(org_id, ...)` 索引；
5. 预置 `org-legacy`、`org-anonymous` 两个组织（演示态与历史数据兜底）。

重复执行安全：列已存在则跳过，回填只针对 `org_id IS NULL`。

## 存量数据归属

线上库当前为演示态（`users=1`、业务表几乎为空），存量行统一落 `org-legacy`，由管理员账号认领：
把该组织的业务行 `UPDATE ... SET org_id = 'org-<管理员 public_id>'`。真实租户数据接入前无需此步。

## 单人流程

提交环节不设双人门禁：`workflow submit` 单人即可放行，但 `history` 里记录 `confirmed_by` 与
`actor`（谁发起、谁提交），保留可追溯性。需要强制双人时再在路由层加策略开关，不动数据模型。
