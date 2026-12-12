# 运维脚本与服务器侧配置（版本化副本）

服务器 `8.155.132.53` 上有几处**不在代码仓库里**但直接影响线上可用性的东西：
备份脚本、日志轮转、journald 上限。它们以前只存在于服务器磁盘上，改了什么没人
知道、回滚也没法做。这里保留版本化副本，改动走 PR。

## nightly-backup.sh → /opt/backup/nightly-backup.sh

2026-12-12 修订（起因：磁盘 40G 用 32G，85%）：

| 项 | 之前 | 现在 |
|---|---|---|
| 单份 configs 备份 | 195M | 69M（排除 `~/.hermes/installs` 等可重建目录） |
| 保留天数 | 7 天 | 3 天（`RETAIN_DAYS` 可覆盖） |
| 备份内 SQLite | 无 | `bizatlas-latest.sqlite` / `rules-latest.sqlite`（`.backup` 一致性快照） |

被排除的目录（原因）：`/root/.hermes/installs`（pip venv 527M，重装即恢复）、
`cache`、`backups`、`logs`、`skills/.hub/index-cache`（51M 索引缓存）、`*.log`、
`node_modules`、`__pycache__`。需要完整归档时：`FULL=1 /opt/backup/nightly-backup.sh`。

## logrotate-rsyslog → /etc/logrotate.d/rsyslog

原配置缺 `su root adm`，而 `/var/log` 是组可写目录，logrotate 会直接
`skipping ... because parent directory has insecure permissions` 跳过——**结论是
syslog 从部署起就没轮转过**，单文件涨到 206M。加 `su root adm` 后按天 + 超过 50M
即时轮转，保留 5 份压缩包。

## journald 上限 → /etc/systemd/journald.conf.d/99-bizatlas.conf

```
[Journal]
SystemMaxUse=200M
SystemMaxFileSize=50M
```

## 已清理的镜像残留

`docker system df` 曾报 1.32G 可回收，逐项核对后只有一个是真的孤儿：

- `golang:1.25`（1.26G，2026-09 拉的）——`/opt/quantlab` 早期 M26 实验镜像的
  多阶段 builder 阶段，Dockerfile 后来改过，全仓库已无任何 `FROM golang`、
  也没有容器引用。已 `docker rmi` 删除。
- `python:3.12.16-alpine3.24`（74.8M）是 quantlab 当前的构建基线（`FROM` 里用
  sha256 钉死），保留，不作为可回收项。
- 其余 5 个（`osrm-backend`、`postgres:17-alpine`、temporal 三件套）都有运行中的
  容器，属在用状态。

删除后 `/` 从 30G/80%（剩 7.6G）到 29G/77%（剩 8.7G）。

## 剩余的根治项

- 真正扩盘仍是根治手段；当前把日常增长从 ~225M/天压到 <80M/天。
