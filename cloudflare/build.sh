#!/usr/bin/env bash
# 构建前把 backend/app 拷进容器构建上下文，然后部署。
# 用法：cd cloudflare && ./build.sh
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"

# 排除 __pycache__ / config.json / 数据库等，镜像里只要有代码
rm -rf "$HERE/container/app"
mkdir -p "$HERE/container/app"
cp -r "$ROOT/backend/app/." "$HERE/container/app/"
find "$HERE/container/app" -type d -name __pycache__ -prune -exec rm -rf {} +
find "$HERE/container/app" -type f \( -name '*.pyc' -o -name 'config.json' -o -name '*.db' \) -delete

echo "copied backend/app -> container/app"
cd "$HERE"
npx wrangler deploy --config wrangler.jsonc
