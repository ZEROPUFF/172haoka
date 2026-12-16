#!/usr/bin/env bash
# 从主项目的 release/ 同步运行文件到本仓库（本机维护用）
# 用法：./sync.sh [release 目录路径]
set -euo pipefail

SRC="${1:-../haoka/release}"
DST="$(cd "$(dirname "$0")" && pwd)"

[ -d "$SRC/backend/app" ] || { echo "找不到 release 目录：$SRC" >&2; exit 1; }

cp -a "$SRC/cloud_app.py" "$SRC/index.html" "$SRC/echarts.min.js" "$SRC/china.json" "$SRC/wechat-qr.jpg" "$DST/"
rm -rf "$DST/backend/app"
cp -a "$SRC/backend/app" "$DST/backend/app"
cp -a "$SRC/backend/requirements.txt" "$SRC/backend/schema.sql" "$DST/backend/"

find "$DST" -name "__pycache__" -type d -prune -exec rm -rf {} + 2>/dev/null || true
find "$DST" -name "*.pyc" -delete 2>/dev/null || true

echo "已从 $SRC 同步到 $DST"
