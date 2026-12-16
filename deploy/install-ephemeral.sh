#!/usr/bin/env bash
# 无持久化部署：适合重启后 / 目录被清空的容器（如你贴的 hoody 机器）。
# 脚本本身也要能被重新拉到 —— 推荐放到 GitHub raw / 自己的静态服务器上，
# 然后在实例的启动钩子里执行一行：
#   curl -fsSL https://<你的地址>/install-ephemeral.sh | \
#     HAOKA_CODE_URL=https://.../code.tar.gz \
#     HAOKA_DB_URL=https://.../haoka.db \
#     LLM_API_KEY=... EMBED_API_KEY=... bash
#
# 必填环境变量：
#   HAOKA_CODE_URL   代码包 tar.gz 地址（含 backend/app、frontend/dist，见下方打包命令）
#   HAOKA_DB_URL     只读数据库地址（可用本机 publish_snapshot.py 推到 R2 的快照）
#   LLM_API_KEY      对话模型 Key
#   EMBED_API_KEY    embedding 模型 Key
# 可选：
#   HAOKA_DIR=/tmp/haoka      运行目录（重启即清空，别放持久化路径）
#   HAOKA_PORT=8123
#   LLM_BASE_URL / LLM_MODEL / LLM_EXTRA_JSON
#   EMBED_BASE_URL / EMBED_MODEL
#   PROXY / SITE_USERNAME / SITE_PASSWORD
#
# 本机打包代码（在 haoka 项目根目录执行，生成的 tar.gz 传到可下载地址）：
#   tar -czf haoka-code.tar.gz backend/app backend/schema.sql \
#       backend/requirements.txt frontend/dist deploy/cloud_app.py cloudflare/web/index.html
set -euo pipefail

APP_DIR="${HAOKA_DIR:-/tmp/haoka}"
PORT="${HAOKA_PORT:-8123}"
HOST="${HAOKA_HOST:-0.0.0.0}"
CODE_URL="${HAOKA_CODE_URL:-}"
DB_URL="${HAOKA_DB_URL:-}"
PY="${PYTHON_BIN:-python3}"

log() { printf '\033[1;32m[install]\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m[error]\033[0m %s\n' "$*" >&2; exit 1; }

[ -n "$CODE_URL" ] || die "缺少 HAOKA_CODE_URL"
[ -n "$DB_URL" ]   || die "缺少 HAOKA_DB_URL"
[ -n "${LLM_API_KEY:-}" ]  || die "缺少 LLM_API_KEY"
[ -n "${EMBED_API_KEY:-}" ] || die "缺少 EMBED_API_KEY"
command -v "$PY" >/dev/null 2>&1 || die "找不到 $PY"
command -v curl >/dev/null 2>&1 || die "需要 curl 来下载代码和数据"

log "运行目录: $APP_DIR（重启后会被清空，属正常现象）"
mkdir -p "$APP_DIR/backend" "$APP_DIR/data"

# 每次启动都重新拉，因为磁盘不保留
log "下载代码包..."
curl -fsSL --retry 3 -o "$APP_DIR/code.tar.gz" "$CODE_URL"
log "下载数据库快照..."
curl -fsSL --retry 3 -o "$APP_DIR/data/haoka.db" "$DB_URL"

log "解压代码..."
tar -xzf "$APP_DIR/code.tar.gz" -C "$APP_DIR"
[ -f "$APP_DIR/backend/app/main.py" ] || die "代码包里没有 backend/app/main.py，检查打包命令"
[ -d "$APP_DIR/frontend/dist" ] || die "代码包里没有 frontend/dist"
# 只读入口 + 只读问答页（打进包了就直接用）
if [ -f "$APP_DIR/deploy/cloud_app.py" ]; then
  cp -a "$APP_DIR/deploy/cloud_app.py" "$APP_DIR/backend/cloud_app.py"
fi
if [ -f "$APP_DIR/cloudflare/web/index.html" ]; then
  cp -a "$APP_DIR/cloudflare/web/index.html" "$APP_DIR/frontend/dist/index.html"
fi
[ -f "$APP_DIR/backend/cloud_app.py" ] || die "代码包里没有 deploy/cloud_app.py，按脚本头部注释重新打包"
rm -f "$APP_DIR/code.tar.gz"

# 从环境变量生成 config.json —— Key 不进代码包，避免泄露
log "生成 config.json（Key 来自环境变量）..."
"$PY" - "$APP_DIR/backend/config.json" <<'PY'
import json, os, sys
cfg = {
    "username": os.environ.get("SITE_USERNAME", ""),
    "password": os.environ.get("SITE_PASSWORD", ""),
    "api": os.environ.get("SITE_API", ""),
    "site": os.environ.get("SITE_URL", ""),
    "note": "",
    "llm": {
        "base_url": os.environ.get("LLM_BASE_URL", "https://api.deepseek.com"),
        "model": os.environ.get("LLM_MODEL", "deepseek-flash"),
        "api_key": os.environ["LLM_API_KEY"],
        "temperature": 0.3,
        "max_tokens": 1200,
        "extra": json.loads(os.environ.get("LLM_EXTRA_JSON", '{"thinking":{"type":"disabled"}}')),
    },
    "proxy": os.environ.get("PROXY", ""),
    "embed": {
        "base_url": os.environ.get("EMBED_BASE_URL", "https://api.siliconflow.cn/v1"),
        "api_key": os.environ["EMBED_API_KEY"],
        "model": os.environ.get("EMBED_MODEL", "BAAI/bge-m3"),
        "batch": 16,
    },
}
cfg["llm_profiles"] = [{
    "id": "cloud", "name": "Cloud LLM", "base_url": cfg["llm"]["base_url"],
    "model": cfg["llm"]["model"], "api_key": cfg["llm"]["api_key"],
    "temperature": 0.3, "max_tokens": 1200, "extra": cfg["llm"]["extra"],
}]
cfg["llm_active"] = "cloud"
with open(sys.argv[1], "w", encoding="utf-8") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)
PY

if [ ! -x "$APP_DIR/backend/.venv/bin/python" ]; then
  log "创建虚拟环境..."
  "$PY" -m venv "$APP_DIR/backend/.venv" \
    || die "venv 创建失败；Debian 需先装：apt-get update && apt-get install -y python3-venv"
fi
log "安装依赖..."
"$APP_DIR/backend/.venv/bin/pip" install -q -r "$APP_DIR/backend/requirements.txt"

# 容器里通常没有 systemd，直接后台起；PID 和日志都在运行目录里
log "启动服务..."
echo $$ > "$APP_DIR/bootstrap.pid"
( cd "$APP_DIR/backend" && nohup ./.venv/bin/python -m uvicorn cloud_app:app \
    --host "$HOST" --port "$PORT" > "$APP_DIR/server.log" 2>&1 & echo $! > "$APP_DIR/server.pid" )

log "等待就绪..."
for i in $(seq 1 30); do
  if curl -fsS --noproxy '*' "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
    log "就绪：http://<服务器IP>:$PORT"
    log "日志：$APP_DIR/server.log   PID: $(cat "$APP_DIR/server.pid")"
    log "提示：重启后这些都会消失，请把本脚本挂到实例的启动钩子上自动重跑。"
    exit 0
  fi
  sleep 1
done

log "服务未在 30 秒内就绪，日志尾部："
tail -30 "$APP_DIR/server.log" 2>/dev/null || true
die "启动失败，请检查上方日志"
