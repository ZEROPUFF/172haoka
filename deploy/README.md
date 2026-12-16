# Linux 部署脚本

两个脚本都只对外暴露**只读问答**（`/api/ask` + 静态页），设置/同步/知识库编辑/小红书等后台接口一概不注册。检索和提示词复用 `backend/app` 现有实现，答案与本机一致。

## 选哪个

| 机器 | 脚本 |
|---|---|
| 重启后 `/` 上的文件**保留** | `install.sh` |
| 重启后**清空**（如 hoody 这类容器） | `install-ephemeral.sh` |

---

## A. 有持久化：`install.sh`

把整个 `haoka` 项目传到服务器（不必传 `.venv` / `node_modules` / `.git`），在项目根目录执行：

```bash
bash deploy/install.sh
```

行为：拷 `backend/app` + `frontend/dist` + `data/haoka.db` + 只读首页到 `/opt/haoka`，建 venv 装依赖，注册 systemd 并启动。`config.json` 已存在就不覆盖（保护 Key）。

可用环境变量：

```bash
HAOKA_DIR=/opt/haoka HAOKA_PORT=8123 HAOKA_HOST=0.0.0.0 \
PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
bash deploy/install.sh
```

Debian 若报 venv 缺失：`apt-get update && apt-get install -y python3-venv`。

更新数据：把新的 `data/haoka.db` 传上去，再 `systemctl restart haoka`。

---

## B. 无持久化：`install-ephemeral.sh`

容器重启后磁盘清空，所以脚本、代码包、数据库都要能从外部地址重新拉。

### 1. 本机打包（在 `haoka` 项目根目录）

```bash
tar -czf haoka-code.tar.gz \
  backend/app backend/schema.sql backend/requirements.txt \
  frontend/dist deploy/cloud_app.py cloudflare/web/index.html
```

把 `haoka-code.tar.gz` 和一个 SQLite 数据库文件（本机 `data/haoka.db`，或 `cloudflare/publish_snapshot.py` 推到 R2 的快照）传到可下载地址。

### 2. 服务器启动钩子

脚本本身也要能被重新拉到（GitHub raw 或任意静态服务器），然后执行：

```bash
curl -fsSL https://<你的地址>/install-ephemeral.sh | \
  HAOKA_CODE_URL=https://<代码包地址>/haoka-code.tar.gz \
  HAOKA_DB_URL=https://<数据库地址>/haoka.db \
  LLM_API_KEY=sk-xxx \
  EMBED_API_KEY=sk-xxx \
  bash
```

Key 从环境变量注入，脚本运行时生成 `config.json`，**不写进代码包**。

可选参数：`HAOKA_DIR`（默认 `/tmp/haoka`）、`HAOKA_PORT`（8123）、`LLM_BASE_URL` / `LLM_MODEL`（默认 DeepSeek）、`EMBED_BASE_URL` / `EMBED_MODEL`（默认硅基流动 bge-m3）、`LLM_EXTRA_JSON`（默认关思考）、`PROXY`。

### 3. 更新数据

重新发布数据库地址指向的新文件，然后重启实例（或重跑上面那条命令）。因为磁盘不保留，实例重启会自动拉最新的。

---

## 验证

```bash
curl http://127.0.0.1:8123/api/health          # {"ok":true}
curl -X POST http://127.0.0.1:8123/api/ask \
  -H 'Content-Type: application/json' \
  -d '{"q":"天津 19元","dry_run":true}'        # 应返回 sources / prompt
curl http://127.0.0.1:8123/api/settings        # 应 404，说明后台没暴露
```

日志：`$HAOKA_DIR/server.log`。

## 已知前提

- 对话和 embedding 都走外部 API，机器只需能出网访问对应域名；上游商品同步没搬上来，数据库更新仍在本机做。
- 硅基流动 embed Key 若已失效，向量检索会跳过、只剩文本检索——先在本机确认 Key 有效再部署。
- 单机 2 核 3G 足够；前端 `dist` 只有 1.7MB，数据库 38MB，20G 磁盘绰绰有余。
