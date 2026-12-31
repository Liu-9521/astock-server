#!/bin/bash
# astock 服务器自动备份
# 备份内容：监控配置/日志/报表/恢复码、代理配置、服务配置
# 位置：/opt/media/backup（Samba 和文件管理可见，方便下载）

set -u
BACKUP_DIR="/opt/media/backup"
DATE="$(date +%Y%m%d_%H%M)"
OUT="$BACKUP_DIR/astock_backup_$DATE.tar.gz"

mkdir -p "$BACKUP_DIR"

# 把 /etc/systemd/system 下的全部 service/timer 单元纳入备份，
# 用相对根目录的路径传给 tar -C /，避免依赖当前工作目录的 glob。
UNIT_FILES=()
for f in /etc/systemd/system/*.service /etc/systemd/system/*.timer; do
  [ -e "$f" ] && UNIT_FILES+=("${f#/}")
done

ERR_LOG="$BACKUP_DIR/astock_backup_${DATE}.tar.err"
tar -czf "$OUT" --exclude='*.apk' \
  -C / \
  opt/astock/config.json \
  opt/astock/logs \
  opt/astock/reports \
  opt/astock/.secrets \
  opt/astock/web \
  opt/astock/main.py \
  opt/astock/webapp.py \
  opt/astock/backup.sh \
  opt/astock/sync_backup_cloud.sh \
  opt/astock/tg_bot.py \
  opt/astock/check_traffic.py \
  opt/astock/daily_traffic.py \
  opt/astock/update_sub.py \
  opt/astock/sync_kuma.py \
  opt/mihomo/config.yaml \
  home/astock/.dsh \
  etc/samba/smb.conf \
  etc/minidlna.conf \
  etc/aria2/aria2.conf \
  "${UNIT_FILES[@]}" \
  etc/sudoers.d/astock-mihomo \
  etc/sudoers.d/dsh-web \
  2>"$ERR_LOG"
RC=$?

if [ "$RC" -eq 0 ]; then
  if [ -s "$ERR_LOG" ]; then
    echo "backup warning: tar stderr saved to $ERR_LOG" >&2
    cat "$ERR_LOG" >&2
  else
    rm -f "$ERR_LOG"
  fi
elif [ "$RC" -eq 1 ]; then
  # GNU tar 退出码 1 表示有文件在读取期间发生变化（如运行中的数据库/日志），
  # 包通常仍完整；用 gzip -t 校验通过则保留备份并记录警告，否则视为失败。
  if gzip -t "$OUT" >/dev/null 2>&1; then
    echo "backup warning: tar exit 1 (files changed while reading); archive verified; see $ERR_LOG" >&2
    cat "$ERR_LOG" >&2
  else
    echo "backup failed: tar exit 1 and gzip integrity check failed; see $ERR_LOG" >&2
    echo "backup failed: tar exit 1, gzip integrity check failed" >> "$ERR_LOG"
    rm -f "$OUT"
    exit 1
  fi
else
  echo "backup failed: tar exit $RC; see $ERR_LOG" >&2
  echo "backup failed: tar exit $RC" >> "$ERR_LOG"
  rm -f "$OUT"
  exit 1
fi

if [ ! -s "$OUT" ]; then
  echo "backup failed: $OUT not created" >&2
  exit 1
fi

# 保留最近 60 天（每天约 28MB，两个月约 1.7GB）
find "$BACKUP_DIR" -maxdepth 1 -name 'astock_backup_*.tar.gz' -mtime +60 -delete 2>/dev/null || true
find "$BACKUP_DIR" -maxdepth 1 -name 'astock_backup_*.tar.err' -mtime +60 -delete 2>/dev/null || true

# 记忆文件独立明文快照：不依赖 tar 解包，Samba 里直接可见
# 注意：这里只增不删主文件，只按 60 天清理历史快照副本
MEM_SNAP="$BACKUP_DIR/memory"
mkdir -p "$MEM_SNAP"
[ -f /home/astock/.dsh/MEMORY.md ] && cp -f /home/astock/.dsh/MEMORY.md "$MEM_SNAP/MEMORY-$(date +%Y%m%d).md"
[ -f /home/astock/.dsh/AGENTS.md ] && cp -f /home/astock/.dsh/AGENTS.md "$MEM_SNAP/AGENTS-$(date +%Y%m%d).md"
find "$MEM_SNAP" -maxdepth 1 -name 'MEMORY-*.md' -mtime +60 -delete 2>/dev/null || true
find "$MEM_SNAP" -maxdepth 1 -name 'AGENTS-*.md' -mtime +60 -delete 2>/dev/null || true

# 归档文件（MEMORY-ARCHIVE.md）：内容变化时才复制，保留 180 天
ARCH_SRC=/home/astock/.dsh/MEMORY-ARCHIVE.md
if [ -f "$ARCH_SRC" ]; then
  NEWH=$(md5sum "$ARCH_SRC" | cut -d' ' -f1)
  LASTF=$(ls -t "$MEM_SNAP"/MEMORY-ARCHIVE-*.md 2>/dev/null | head -1)
  if [ -z "$LASTF" ] || [ "$NEWH" != "$(md5sum "$LASTF" | cut -d' ' -f1)" ]; then
    cp -f "$ARCH_SRC" "$MEM_SNAP/MEMORY-ARCHIVE-$(date +%Y%m%d).md"
    echo "archived: MEMORY-ARCHIVE-$(date +%Y%m%d).md"
  fi
fi
find "$MEM_SNAP" -maxdepth 1 -name 'MEMORY-ARCHIVE-*.md' -mtime +180 -delete 2>/dev/null || true


echo "backup done: $OUT ($(du -h "$OUT" 2>/dev/null | cut -f1))"
