#!/usr/bin/env bash
# 有持久化部署：适合重启后 / 目录内容保留的机器。
# 把整个 haoka 项目传到服务器，在项目根目录执行：
#   bash deploy/install.sh
# 可用环境变量覆盖：
#   HAOKA_DIR=/opt/haoka    安装目录
#   HAOKA_PORT=8123         监听端口（对外服务请配合防火墙/反代）
#   HAOKA_HOST=0.0.0.0      监听地址；只给本机用可设 127.0.0.1
#   PIP_INDEX_URL=...       国内机器可设清华源加速
set -euo pipefail

SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"
APP_DIR="${HAOKA_DIR:-/opt/haoka}"
PORT="${HAOKA_PORT:-8123}"
HOST="${HAOKA_HOST:-0.0.0.0}"
PY="${PYTHON_BIN:-python3}"

log() { printf '\033[1;32m[install]\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m[error]\033[0m %s\n' "$*" >&2; exit 1; }

[ -f "$SRC_DIR/backend/app/main.py" ] || die "找不到 $SRC_DIR/backend/app/main.py，请在项目根目录执行"
[ -f "$SRC_DIR/data/haoka.db" ] || die "找不到 data/haoka.db"
command -v "$PY" >/dev/null 2>&1 || die "找不到 $PY"

log "安装目录: $APP_DIR  端口: $PORT  监听: $HOST"
mkdir -p "$APP_DIR"

# 只拷运行所需文件，避开 .venv / node_modules / .git / 临时产物
# 注意：backend 下的 config.json 和 .venv 是"状态"，不能跟着 app 一起删。
log "复制代码与数据..."
rm -rf "$APP_DIR/backend/app" "$APP_DIR/frontend" "$APP_DIR/data"
mkdir -p "$APP_DIR/backend" "$APP_DIR/frontend" "$APP_DIR/data"
cp -a "$SRC_DIR/backend/app" "$APP_DIR/backend/app"
cp -a "$SRC_DIR/backend/schema.sql" "$APP_DIR/backend/" 2>/dev/null || true
cp -a "$SRC_DIR/backend/requirements.txt" "$APP_DIR/backend/"
cp -a "$SRC_DIR/deploy/cloud_app.py" "$APP_DIR/backend/cloud_app.py"
cp -a "$SRC_DIR/frontend/dist" "$APP_DIR/frontend/dist"
# 静态首页换成只读问答页，覆盖本机管理后台首页（assets 留着不碍事）
[ -f "$SRC_DIR/cloudflare/web/index.html" ] && cp -a "$SRC_DIR/cloudflare/web/index.html" "$APP_DIR/frontend/dist/index.html"
cp -a "$SRC_DIR/data/haoka.db" "$APP_DIR/data/haoka.db"
for extra in "$SRC_DIR"/data/haoka.db-wal "$SRC_DIR"/data/haoka.db-shm; do
  [ -f "$extra" ] && cp -a "$extra" "$APP_DIR/data/"
done
[ -d "$SRC_DIR/kb_extra" ] && cp -a "$SRC_DIR/kb_extra" "$APP_DIR/kb_extra"

# config.json 不覆盖已有配置（Key 只在首次放置）
if [ -f "$APP_DIR/backend/config.json" ]; then
  log "保留已有 config.json（未覆盖）"
elif [ -f "$SRC_DIR/backend/config.json" ]; then
  cp -a "$SRC_DIR/backend/config.json" "$APP_DIR/backend/config.json"
  log "已放入 config.json —— 请确认里面的 API Key 是正确的"
else
  die "没有 backend/config.json，请先从本机配置一份再传上来"
fi

# 依赖
if [ ! -x "$APP_DIR/backend/.venv/bin/python" ]; then
  log "创建虚拟环境..."
  "$PY" -m venv "$APP_DIR/backend/.venv" \
    || die "venv 创建失败；Debian 需先装：apt-get update && apt-get install -y python3-venv"
fi
log "安装依赖（fastapi / uvicorn / pydantic）..."
"$APP_DIR/backend/.venv/bin/pip" install -q -r "$APP_DIR/backend/requirements.txt"

# systemd（有 systemd 才注册；容器里通常没有）
if command -v systemctl >/dev/null 2>&1 && [ -d /etc/systemd/system ]; then
  UNIT=/etc/systemd/system/haoka.service
  log "写入 systemd 服务: $UNIT"
  cat > "$UNIT" <<EOF
[Unit]
Description=Haoka Ask API
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$APP_DIR/backend
ExecStart=$APP_DIR/backend/.venv/bin/python -m uvicorn cloud_app:app --host $HOST --port $PORT
Restart=on-failure
RestartSec=3
StandardOutput=append:$APP_DIR/server.log
StandardError=append:$APP_DIR/server.log

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable haoka.service
  systemctl restart haoka.service
  START_MODE=systemd
else
  log "未检测到 systemd，改用 nohup 后台运行"
  pkill -f "uvicorn cloud_app:app" 2>/dev/null || true
  ( cd "$APP_DIR/backend" && nohup ./.venv/bin/python -m uvicorn cloud_app:app \
      --host "$HOST" --port "$PORT" > "$APP_DIR/server.log" 2>&1 & )
  START_MODE=nohup
fi

# 等健康检查
log "等待服务就绪..."
for i in $(seq 1 30); do
  if curl -fsS --noproxy '*' "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
    log "就绪：http://<服务器IP>:$PORT   （启动方式: $START_MODE）"
    log "日志：$APP_DIR/server.log"
    exit 0
  fi
  sleep 1
done

log "服务未在 30 秒内就绪，日志尾部："
tail -30 "$APP_DIR/server.log" 2>/dev/null || true
die "启动失败，请检查上方日志"
