#!/bin/bash
# 每日备份：配置 + 系统单元 + Temporal 库。
#
# 2026-12-12 修订（磁盘 85% 时做的口径清理）：
#   1) 默认排除「可重建」的重目录——/root/.hermes/installs（pip venv 共 527M）、
#      cache、backups、logs、skills/.hub/index-cache。它们以前每天都进 tar，
#      导致单个压缩包 195M、7 天占 1.6G，而这些内容重装/重跑即可恢复。
#      需要完整归档时跑 `FULL=1 /opt/backup/nightly-backup.sh`。
#   2) 保留天数 7 → 3（每天一份，仍够回滚到前天/大前天）。
#   3) 备份前先做 SQLite 一致性快照（.backup），不直接复制正在写的库。
# 线上原件备份：/opt/backup/nightly-backup.sh.bak-20261212
set -euo pipefail
BACKUP_DIR=/opt/backup/daily
DATE=$(date +%Y%m%d)
RETAIN_DAYS="${RETAIN_DAYS:-3}"
FULL="${FULL:-0}"

mkdir -p "$BACKUP_DIR"

EXCLUDES=(
  --exclude='*/__pycache__'
  --exclude='*.pyc'
  --exclude='*.log'
  --exclude='*/node_modules'
)
if [ "$FULL" != "1" ]; then
  EXCLUDES+=(
    --exclude='/root/.hermes/installs'
    --exclude='/root/.hermes/cache'
    --exclude='/root/.hermes/backups'
    --exclude='/root/.hermes/logs'
    --exclude='/root/.hermes/skills/.hub/index-cache'
  )
fi

echo "[$(date)] Starting nightly backup (FULL=$FULL RETAIN=${RETAIN_DAYS}d)..."
echo "  - packing configs..."
tar czf "$BACKUP_DIR/configs-${DATE}.tar.gz" "${EXCLUDES[@]}" \
  /opt/startup-intel/ \
  /opt/gpu-monitor/ \
  /opt/hermes-mcp/workspace/ \
  /root/.hermes/config.yaml \
  /root/.hermes/.env \
  /root/.hermes/skills/ \
  /root/.hermes/state/ \
  /root/.hermes/installs/ \
  /root/.hermes/cache/ \
  /root/.hermes/backups/ \
  /root/.hermes/logs/ \
  /usr/local/lib/hermes-agent/pyproject.toml \
  /opt/mihomo/config.yaml \
  /etc/nginx/sites-available/ \
  /etc/nginx/sites-enabled/ \
  /etc/systemd/system/bizatlas*.service \
  /etc/systemd/system/cardio*.service \
  /etc/systemd/system/redtrip*.service \
  /etc/systemd/system/lifetrip*.service \
  /etc/systemd/system/hermes-*.service \
  /etc/systemd/system/mihomo.service \
  /etc/systemd/system/glm-relay.service \
  /opt/backup/nightly-backup.sh \
  /etc/logrotate.d/bizatlas \
  /opt/temporal/docker-compose.yml \
  /opt/temporal/dynamic_config.yaml \
  /etc/iptables/rules.v4 \
  2>/dev/null || true

echo "  - sqlite consistent snapshot (bizatlas + rules)..."
python3 - <<'PY' || echo "  WARN: sqlite snapshot failed"
import sqlite3, pathlib
out = pathlib.Path("/opt/backup/daily")
for name in ("bizatlas.sqlite", "rules.sqlite"):
    src = pathlib.Path("/opt/bizatlas/data") / name
    if not src.exists():
        continue
    dst = out / f"{src.stem}-latest.sqlite"
    con = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    bak = sqlite3.connect(str(dst))
    with bak:
        con.backup(bak)
    bak.close(); con.close()
    print(f"    {name} -> {dst.name}")
PY

echo "  - dumping Temporal DB..."
docker exec temporal-temporal-postgresql-1 \
  pg_dump -U temporal temporal 2>/dev/null | gzip > "$BACKUP_DIR/temporal-db-${DATE}.sql.gz" || \
  echo "  WARN: Temporal DB dump failed"

echo "  - cleaning old backups (keep ${RETAIN_DAYS}d)..."
find "$BACKUP_DIR" -name "*.tar.gz" -mtime +${RETAIN_DAYS} -delete 2>/dev/null || true
find "$BACKUP_DIR" -name "*.sql.gz" -mtime +${RETAIN_DAYS} -delete 2>/dev/null || true

echo "[$(date)] Backup complete:"
ls -lh "$BACKUP_DIR/"*-${DATE}* 2>/dev/null
echo "  Total: $(du -sh $BACKUP_DIR | cut -f1) | Free: $(df -h / | tail -1 | awk '{print $4}')"
