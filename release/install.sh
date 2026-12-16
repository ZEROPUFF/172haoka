#!/usr/bin/env bash
# 自包含发布目录的安装脚本 —— 只需把整个 release/ 传到服务器。
# 在 release/ 目录下执行：bash install.sh
# 覆盖变量：HAOKA_DIR=/opt/haoka  HAOKA_PORT=8123  HAOKA_HOST=0.0.0.0
set -euo pipefail

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="${HAOKA_DIR:-/opt/haoka}"
PORT="${HAOKA_PORT:-8123}"
HOST="${HAOKA_HOST:-0.0.0.0}"
PY="${PYTHON_BIN:-python3}"

log() { printf '\033[1;32m[install]\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m[error]\033[0m %s\n' "$*" >&2; exit 1; }

for f in "$SRC_DIR/backend/app/main.py" "$SRC_DIR/backend/config.json" \
         "$SRC_DIR/data/haoka.db" "$SRC_DIR/cloud_app.py" "$SRC_DIR/index.html" \
         "$SRC_DIR/echarts.min.js" "$SRC_DIR/china.json" "$SRC_DIR/wechat-qr.jpg"; do
  [ -f "$f" ] || die "发布目录缺文件：$f —— 重新从本机打包整个 release/"
done
command -v "$PY" >/dev/null 2>&1 || die "找不到 $PY"

log "源目录: $SRC_DIR   安装到: $APP_DIR   端口: $PORT   监听: $HOST"
mkdir -p "$APP_DIR/backend" "$APP_DIR/frontend" "$APP_DIR/data"

# 代码与数据整体覆盖；config.json 和 .venv 保留现状
log "复制代码与数据..."
rm -rf "$APP_DIR/backend/app" "$APP_DIR/frontend" "$APP_DIR/data"
mkdir -p "$APP_DIR/frontend/dist" "$APP_DIR/data"
cp -a "$SRC_DIR/backend/app" "$APP_DIR/backend/app"
cp -a "$SRC_DIR/backend/schema.sql" "$SRC_DIR/backend/requirements.txt" "$APP_DIR/backend/"
cp -a "$SRC_DIR/index.html" "$SRC_DIR/echarts.min.js" "$SRC_DIR/china.json" "$SRC_DIR/wechat-qr.jpg" "$APP_DIR/frontend/dist/"   # 顾客端单页 + 本地静态资源
cp -a "$SRC_DIR/data/haoka.db" "$APP_DIR/data/haoka.db"
for extra in "$SRC_DIR"/data/haoka.db-wal "$SRC_DIR"/data/haoka.db-shm; do
  [ -f "$extra" ] && cp -a "$extra" "$APP_DIR/data/"
done
cp -a "$SRC_DIR/cloud_app.py" "$APP_DIR/backend/cloud_app.py"

if [ -f "$APP_DIR/backend/config.json" ]; then
  log "保留已有 config.json（未覆盖）"
else
  cp -a "$SRC_DIR/backend/config.json" "$APP_DIR/backend/config.json"
  log "已放入 config.json —— 确认里面的 API Key 有效（尤其 embed Key）"
fi

if [ ! -x "$APP_DIR/backend/.venv/bin/python" ]; then
  log "创建虚拟环境..."
  "$PY" -m venv "$APP_DIR/backend/.venv" \
    || die "venv 创建失败；Debian 需先：apt-get update && apt-get install -y python3-venv"
fi
log "安装依赖..."
"$APP_DIR/backend/.venv/bin/pip" install -q -r "$APP_DIR/backend/requirements.txt"

if command -v systemctl >/dev/null 2>&1 && [ -d /etc/systemd/system ]; then
  UNIT=/etc/systemd/system/haoka.service
  log "写入 systemd 服务: $UNIT"
  cat > "$UNIT" <<EOF
[Unit]
Description=Haoka Read-only Ask API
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
  MODE=systemd
else
  log "无 systemd，改用 nohup"
  pkill -f "uvicorn cloud_app:app" 2>/dev/null || true
  ( cd "$APP_DIR/backend" && nohup ./.venv/bin/python -m uvicorn cloud_app:app \
      --host "$HOST" --port "$PORT" > "$APP_DIR/server.log" 2>&1 & )
  MODE=nohup
fi

log "等待就绪..."
for i in $(seq 1 30); do
  if curl -fsS --noproxy '*' "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
    log "就绪：http://<服务器IP>:$PORT  （$MODE）"
    log "日志：$APP_DIR/server.log"
    exit 0
  fi
  sleep 1
done
log "30 秒未就绪，日志尾部："
tail -30 "$APP_DIR/server.log" 2>/dev/null || true
die "启动失败"
