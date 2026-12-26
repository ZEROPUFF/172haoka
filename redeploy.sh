#!/usr/bin/env bash
# 172号卡 · 一键重新部署（hoody）
# 作用：备份 config.json / token.json / data/ 后，删掉旧项目目录，从 GitHub 的 web 分支
#       重新 clone，还原备份，重建并启动 Docker 容器，做健康检查，并写入每日自动同步的 crontab。
#
# 用法（在 hoody 上 root 执行）：
#   bash redeploy.sh
# 或：
#   curl -fsSL https://raw.githubusercontent.com/ZEROPUFF/172haoka/web/redeploy.sh | bash
#
# 可选环境变量：
#   APP_DIR=/root/172haoka-web  REPO=https://github.com/ZEROPUFF/172haoka.git
#   BRANCH=web  HAOKA_PORT=8123  BAK_ROOT=/root/172haoka-backup
set -euo pipefail

REPO="${REPO:-https://github.com/ZEROPUFF/172haoka.git}"
BRANCH="${BRANCH:-web}"
APP_DIR="${APP_DIR:-$HOME/172haoka-web}"
PORT="${HAOKA_PORT:-8123}"
TS="$(date +%Y%m%d-%H%M%S)"
BAK_ROOT="${BAK_ROOT:-$HOME/172haoka-backup}"
BAK="$BAK_ROOT/$TS"
NEW_DIR="$HOME/.172haoka-new-$TS"
OLD_DIR="${APP_DIR}.old-$TS"

log()  { printf '\n\033[1;32m[一键重装]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[注意]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[失败]\033[0m %s\n' "$*" >&2; exit 1; }

# ---------- 0. 安全检查 ----------
case "$APP_DIR" in
  ""|"/"|"$HOME"|"$HOME/") die "APP_DIR 不安全：'$APP_DIR'，已中止" ;;
esac
for cmd in git docker curl; do
  command -v "$cmd" >/dev/null 2>&1 || die "缺少命令：$cmd"
done
docker compose version >/dev/null 2>&1 || die "缺少 docker compose 插件"
[ -d "$APP_DIR" ] || die "找不到旧部署目录 $APP_DIR（首次部署请按 README 操作）"
[ -f "$APP_DIR/backend/config.json" ] || die "缺少 $APP_DIR/backend/config.json，已中止（避免丢配置）"
[ -f "$APP_DIR/data/haoka.db" ] || die "缺少 $APP_DIR/data/haoka.db，已中止（避免丢库）"

# ---------- 1. 先把新代码拉到临时目录（失败不影响旧服务） ----------
log "拉取 $BRANCH 分支到临时目录：$NEW_DIR"
rm -rf "$NEW_DIR"
git clone -q -b "$BRANCH" --single-branch "$REPO" "$NEW_DIR" \
  || die "git clone 失败，旧部署未受影响"

# ---------- 2. 停旧容器，备份密钥 / 登录态 / 数据库 ----------
log "停止旧容器"
( cd "$APP_DIR" && docker compose down --remove-orphans ) || true
docker rm -f haoka-web >/dev/null 2>&1 || true

log "备份配置与数据到：$BAK"
mkdir -p "$BAK/backend" "$BAK/data"
cp -a "$APP_DIR/backend/config.json" "$BAK/backend/config.json"
if [ -f "$APP_DIR/token.json" ] && [ ! -d "$APP_DIR/token.json" ]; then
  cp -a "$APP_DIR/token.json" "$BAK/token.json"
fi
cp -a "$APP_DIR/data/." "$BAK/data/"
[ -s "$BAK/data/haoka.db" ] || die "数据库备份为空，已中止（旧目录仍在：$APP_DIR）"
chmod 600 "$BAK/backend/config.json" 2>/dev/null || true
if [ -f "$BAK/token.json" ]; then chmod 600 "$BAK/token.json" 2>/dev/null || true; fi

# ---------- 3. 还原到新代码目录 ----------
log "还原配置与数据到新代码目录"
mkdir -p "$NEW_DIR/backend" "$NEW_DIR/data"
cp -a "$BAK/backend/config.json" "$NEW_DIR/backend/config.json"
cp -a "$BAK/data/." "$NEW_DIR/data/"
if [ -f "$BAK/token.json" ]; then
  cp -a "$BAK/token.json" "$NEW_DIR/token.json"
else
  echo '{}' > "$NEW_DIR/token.json"
fi
chmod 600 "$NEW_DIR/backend/config.json" "$NEW_DIR/token.json" 2>/dev/null || true
find "$NEW_DIR" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true

# ---------- 4. 新目录替换旧目录（旧目录先改名保留，成功后再删） ----------
log "替换旧目录 $APP_DIR"
mv "$APP_DIR" "$OLD_DIR"
if ! mv "$NEW_DIR" "$APP_DIR"; then
  warn "替换失败，恢复旧目录"
  mv "$OLD_DIR" "$APP_DIR"
  die "替换失败"
fi

# ---------- 5. 构建并启动 ----------
log "构建并启动容器（首次构建约需 1~2 分钟）"
cd "$APP_DIR"
if ! docker compose up -d --build; then
  warn "构建或启动失败。旧目录保留在：$OLD_DIR；数据备份在：$BAK"
  die "请查看上方输出排查（旧服务已停，修复后可 cd $OLD_DIR && docker compose up -d）"
fi

# ---------- 6. 健康检查 ----------
log "等待服务就绪"
ok=0
for _ in $(seq 1 45); do
  if curl -fsS --noproxy '*' --max-time 3 "http://127.0.0.1:$PORT/api/health" 2>/dev/null | grep -q '"ok"'; then
    ok=1
    break
  fi
  sleep 2
done
if [ "$ok" != 1 ]; then
  warn "健康检查未通过，最后 60 行日志："
  docker compose logs --tail=60 haoka-web || true
  warn "旧目录保留在：$OLD_DIR；数据备份在：$BAK"
  die "启动失败，请查看日志排查"
fi
log "服务已就绪：http://127.0.0.1:$PORT"
if curl -fsS --noproxy '*' --max-time 10 "http://127.0.0.1:$PORT/api/rank?province=%E5%B1%B1%E4%B8%9C" >/dev/null 2>&1; then
  log "榜单接口检查通过"
else
  warn "榜单接口检查失败（页面可能仍可用，请查看日志）"
fi

# 启动成功，清理改名保留的旧目录
rm -rf "$OLD_DIR"

# ---------- 7. 写入每日自动同步 crontab（幂等） ----------
# 目标：北京时间每天 06:00（UTC 22:00），按服务器当前时区换算 cron 的小时
tzoff="$(date +%z)"   # 例如 +0000 / +0800
if [ "${tzoff:0:1}" = "-" ]; then
  off_h=$(( -10#${tzoff:1:2} ))
else
  off_h=$(( 10#${tzoff:1:2} ))
fi
cron_hour=$(( (22 + off_h + 24) % 24 ))

if command -v crontab >/dev/null 2>&1; then
  CRON_LINE="$cron_hour 0 * * * cd \"$APP_DIR\" && flock -n /tmp/haoka-sync.lock docker compose exec -T haoka-web python sync_once.py >> \"$HOME/haoka-sync.log\" 2>&1"
  TMP_CRON="$(mktemp)"
  crontab -l 2>/dev/null | grep -v 'sync_once.py' > "$TMP_CRON" || true
  echo "$CRON_LINE" >> "$TMP_CRON"
  crontab "$TMP_CRON"
  rm -f "$TMP_CRON"
  log "定时同步已写入 crontab：每天 $cron_hour:00（服务器时区 $(date +%Z)，对应北京时间 06:00）"
else
  warn "系统里没有 crontab 命令，已跳过定时任务；请手动安装 cron"
fi

log "全部完成"
echo "    备份位置：$BAK"
echo "    查看日志：cd $APP_DIR && docker compose logs -f haoka-web"
echo "    手动同步：cd $APP_DIR && docker compose exec -T haoka-web python sync_once.py"
