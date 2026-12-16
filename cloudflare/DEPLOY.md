# 云端问答部署

把**用户看的问答**部署到 Cloudflare，本机后台继续做同步和数据维护。
检索与提示词完全复用 `backend/app`，检索行为跟本机一致。

## 架构

```
客户浏览器 → Pages/Worker 静态页 → Worker → Container(FastAPI + 本地 SQLite)
                                                ↑
本机后台同步 → publish_snapshot.py → R2 快照 ───┘ (容器启动时拉取)
```

- 云端**只读**：只有 `/api/ask` 和 `/api/ask/stream`，没有任何后台管理接口。
- 本机后台：照旧双击 `start.bat`，同步完自动推快照。
- 你的电脑不用一直开着。云端容器闲置 10 分钟休眠，有请求自动唤醒（冷启动约 3–10 秒，含下载 28MB 快照）。

## 成本

Workers Paid **$5/月**是硬门槛（Containers 只在付费档可用）。
实际用量：1/4 vCPU / 1GiB 常驻约 $6–7/月，R2 10GB 免费额度内，合计约 **$11–12/月**。
不用 Cloudflare 就只有本机问答，不产生任何费用——`cloudflare/r2.env` 不存在时发布步骤自动跳过。

## 一次性准备

1. Cloudflare 控制台 → R2 → 创建 bucket，名字填进 `wrangler.jsonc` 的 `R2_BUCKET`（示例 `haoka-data`）。
2. R2 → Manage R2 API Tokens → 新建 token，权限 **Object Read & Write**，限定这个 bucket。记下 Access Key ID / Secret。
3. 本机 Node 22 已装。确认 Docker Desktop 正在运行（部署时要构建镜像）：
   ```bash
   docker info
   ```
4. 复制配置模板并填写：
   ```bash
   cp cloudflare/r2.env.example cloudflare/r2.env
   ```
   `R2_ACCOUNT_ID` 在 Cloudflare 控制台右侧栏。`WORKER_URL` / `WORKER_ADMIN_TOKEN` 先留空，部署完再填。

## 部署

```bash
cd cloudflare
npm i -D wrangler          # 首次
npx wrangler login         # 若未登录

# 把 secret 写进 Worker（交互式输入，不会落盘到 git）
npx wrangler secret put R2_ACCOUNT_ID
npx wrangler secret put R2_ACCESS_KEY_ID
npx wrangler secret put R2_SECRET_ACCESS_KEY
npx wrangler secret put LLM_API_KEY
npx wrangler secret put EMBED_API_KEY
npx wrangler secret put WORKER_ADMIN_TOKEN   # 自己编一串长随机串

./build.sh                 # 拷 backend/app → 构建镜像 → 部署
```

部署完记下 Worker 地址（`https://haoka-ask.<subdomain>.workers.dev`），回填到 `cloudflare/r2.env` 的 `WORKER_URL`，`WORKER_ADMIN_TOKEN` 填刚才那串。

LLM / embed 的 base_url 和 model 在 `wrangler.jsonc` 的 `vars` 里，默认是 DeepSeek + 硅基流动，要换改那里再重新 `./build.sh`。

## 首次推数据 + 日常同步

```bash
# 首次：本机手动推一次
python cloudflare/publish_snapshot.py

# 验证：应返回 5 张表的行数
curl https://haoka-ask.<subdomain>.workers.dev/api/status
```

之后不用管。每次在本机后台点「数据同步」，收尾会自动执行发布：
- 导出 5 张表 → 推 R2 → 通知 Worker 停掉容器 → 下次请求自动重启拉新快照。
- 发布失败会在同步结果的 `index.cloud` 字段里报错，不会静默。

## 手动操作

```bash
# 只导出快照到本地，不上传（检查数据用）
python cloudflare/publish_snapshot.py --dry-run --keep ./snapshot.db

# 只重新上传 + 通知重载（数据没变、云端容器需要刷新时）
python cloudflare/publish_snapshot.py

# 看云端状态
curl <worker-url>/api/status

# 强制停容器（下次请求重建）
curl -X POST <worker-url>/admin/reload -H "X-Admin-Token: <你的token>"
```

## 关键文件

| 文件 | 作用 |
|---|---|
| `cloudflare/publish_snapshot.py` | 本机：导出快照 → 推 R2 → 通知重载 |
| `cloudflare/build.sh` | 拷 backend/app 进镜像上下文 → 构建部署 |
| `cloudflare/Dockerfile` | Python 3.13 + FastAPI，只装 3 个依赖 |
| `cloudflare/container/fetch_snapshot.py` | 容器启动：拉快照 + 用 secret 生成 config.json |
| `cloudflare/container/server.py` | 容器入口：只暴露问答 API |
| `cloudflare/worker/index.js` | Worker：路由 + 单实例容器 + admin/reload |
| `cloudflare/web/index.html` | 用户端问答页，零依赖单文件 |
| `cloudflare/wrangler.jsonc` | 部署配置 |

## 已知限制

- **单实例**：`singleton`，SQLite 单写者，不能横向扩容。代理商自用足够。
- **冷启动**：休眠后首个请求要下载 28MB 快照，约 3–10 秒。要常驻可把 `IDLE_MS` 调大（但持续计费）。
- **Key 不进镜像**：LLM / embed / R2 的 Key 全是 Worker secret，容器内由启动脚本写 config.json。
- **Token 失效**：当前本机 config 里硅基流动的 embed Key 已 401，向量检索会跳过。部署前先在本机设置页换有效 Key，推到云端才完整。
