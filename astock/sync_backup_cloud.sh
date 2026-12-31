#!/bin/bash
# 云备份：只同步"小而关键"的部分  （SKIP_BIG 标记：大 tar 包不同步云端）
# /opt/media/backup 里的 astock_backup_*.tar.gz 每天约 556MB、60 天 33GB，云端扛不住
# 云端只存：① memory 明文快照 ② extra 小包（约 20K/天）③ 云端保留 14 天
set -u
# rclone 配置在 astock 用户目录；systemd 服务以 root 运行，需显式指定配置
export RCLONE_CONFIG="/home/astock/.config/rclone/rclone.conf"
LOG="/opt/astock/sync_backup.log"
say() { echo "[$(date '+%F %T')] $*" | tee -a "$LOG"; }

say "===== 云同步开始 ====="

ok=0
for i in 1 2 3; do
  if rclone lsd "alist:/夸克/" >/dev/null 2>&1; then ok=1; break; fi
  say "alist 第 $i 次不可达，30s 后重试"
  sleep 30
done
if [ "$ok" != "1" ]; then
  say "alist 重试 3 次仍不可达，跳过（systemctl status alist）"
  exit 1
fi

say "同步 memory 快照"
rclone sync /opt/media/backup/memory/ "alist:/夸克/astock-backup/memory/" >>"$LOG" 2>&1
say "memory 结果: $?"

say "同步 extra 小备份"
rclone sync /opt/media/backup-extra/ "alist:/夸克/astock-backup/extra/" >>"$LOG" 2>&1
say "extra 结果: $?"

say "清理云端 14 天前的 extra 包"
rclone delete "alist:/夸克/astock-backup/extra/" --min-age 14d --include "*.tar.gz" >>"$LOG" 2>&1
say "清理结果: $?"

say "同步密钥文件（600 权限，仅本人网盘）"
# 每次云同步前从当前 secrets.json 生成当日快照，避免 30 天清理后云端/本地没有新快照
SEC_SRC="/home/astock/.dsh/secrets.json"
SEC_DIR="/opt/media/backup-secrets"
SEC_DST="$SEC_DIR/secrets-$(date +%Y%m%d).json"
mkdir -p "$SEC_DIR"
if [ -f "$SEC_SRC" ]; then
  if [ ! -s "$SEC_DST" ] || ! cmp -s "$SEC_SRC" "$SEC_DST"; then
    # 不要用 cp -p：会保留源文件的旧 mtime，可能被下面的 30 天清理立刻删掉
    cp "$SEC_SRC" "$SEC_DST"
    chmod 600 "$SEC_DST"
    if [ "$(id -u)" = "0" ]; then chown astock:astock "$SEC_DST"; fi
    say "secrets 快照已生成/更新: $SEC_DST"
  else
    say "secrets 快照未变化: $SEC_DST"
  fi
  # 与云端清理策略一致，本地保留最近 30 天
  find "$SEC_DIR" -maxdepth 1 -name 'secrets-*.json' -mtime +30 -delete 2>/dev/null || true
else
  say "secrets 源文件不存在，跳过快照: $SEC_SRC"
fi
rclone sync /opt/media/backup-secrets/ "alist:/夸克/astock-backup/secrets/" >>"$LOG" 2>&1
say "secrets 结果: $?"
rclone delete "alist:/夸克/astock-backup/secrets/" --min-age 30d --include "*.json" >>"$LOG" 2>&1
say "secrets 云端清理结果: $?"

say "===== 云同步结束 ====="
