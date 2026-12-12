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

## 已知的下一步（未做，需拍板）

- `/var/lib/docker` 仍有约 1.3G 可回收镜像（`golang:1.25` 1.26G、`postgres:16` 642M、
  `osrm-backend` 等），但可能属于其他项目、删了要重新 pull，未擅自动手。
  需要时：`docker image prune -a`（会删所有无容器引用的镜像）。
- 真正扩盘仍是根治手段；当前把日常增长从 ~225M/天压到 <80M/天。
