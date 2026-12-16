# 172号卡 · 顾客端只读问答（Docker）

172 号卡给顾客用的只读问答服务：**智能问答 + 地区性价比榜单**。
自包含 Docker 部署，只需要 `docker compose`，不依赖主项目的管理后台、同步、小红书等功能。

只注册这些接口，其余后台接口一律 404：

- `GET /api/health`
- `POST /api/ask`
- `GET /api/rank?province=山东`
- 以及静态顾客页（`/`、`/echarts.min.js`、`/china.json`）

## 目录

```
Dockerfile            镜像定义（python:3.12-slim + fastapi）
docker-compose.yml    端口 / 卷挂载
cloud_app.py          只读入口
backend/app/          检索、问答、榜单实现
backend/{requirements.txt,schema.sql}
index.html            顾客页（单文件）
echarts.min.js        本地 ECharts（不依赖 CDN）
china.json            本地省份轮廓 GeoJSON（不依赖外网）
data/                 运行时放 haoka.db（不入库）
backend/config.json   运行时放密钥（不入库）
```

**密钥和数据库不在仓库里**，需要在服务器本地各放一份：

- `backend/config.json`：模型 Key（`embed` Key 必须有效）
- `data/haoka.db`：业务数据库快照

## 部署（服务器）

```bash
# 1. 拉代码（只拉 web 分支，不含管理后台等无关代码）
git clone -b web --single-branch https://github.com/ZEROPUFF/172haoka.git ~/172haoka-web
cd ~/172haoka-web

# 2. 放入密钥与数据库（从本机 scp，或从旧目录复制）
#    本机：
#      scp release/backend/config.json root@<服务器IP>:~/172haoka-web/backend/
#      scp release/data/haoka.db        root@<服务器IP>:~/172haoka-web/data/
#    如果服务器上还有旧的 /opt/haoka 部署，也可以直接复制：
#      cp /opt/haoka/backend/config.json ~/172haoka-web/backend/
#      cp /opt/haoka/data/haoka.db       ~/172haoka-web/data/
mkdir -p data

# 3. 启动
docker compose up -d --build
```

看到 `haoka-web` 状态为 healthy 即完成。访问 `http://<服务器IP>:8123`。

> 之前用 systemd 装在 8123 的，先停掉免得端口冲突：
> `systemctl disable --now haoka.service`（或在 compose 里换端口 `HAOKA_PORT=8124`）。

国内构建慢可以指定 pip 源：

```bash
PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple docker compose up -d --build
```

## 验证

```bash
curl http://127.0.0.1:8123/api/health                       # {"ok":true}
curl 'http://127.0.0.1:8123/api/rank?province=山东'        # 山东可办 Top10
curl -I http://127.0.0.1:8123/echarts.min.js                # 200
curl http://127.0.0.1:8123/api/settings                     # 404 = 后台没暴露
```

日志：`docker compose logs -f haoka-web`。

## 日常更新

代码更新（本机 `git push` 后，服务器）：

```bash
cd ~/172haoka-web
git pull
docker compose up -d --build
```

### 数据自动同步（服务器自己拉号卡平台）

服务器可以定时自己登录号卡后台、同步手机卡/靓号、补详情、重建分块和补向量，不需要本机传库。宽带不在自动同步范围内。

初始化一次：

```bash
cd ~/172haoka-web
[ -f token.json ] || echo '{}' > token.json   # 必须先有普通文件，否则 docker 会把它建成目录
chmod 600 token.json
docker compose up -d --build                  # 重新创建容器，挂载 token.json
docker compose exec -T haoka-web python sync_once.py   # 首次手动跑一次，验证登录与同步
```

`sync_once.py` 的行为：先校验 `token.json`；失效或为空时自动抓验证码图片，用 `config.json` 里当前激活的对话模型（需带 `vision` 能力，如 `claude-haiku-5.5`）识别并重新登录，写回 `token.json`；随后同步手机卡/靓号通道（不同步宽带），索引收尾由同步流程自动完成。日志会打印每次同步的 total/inserted/updated/offsale 与登录重试情况。

加到 crontab（`crontab -e`，按服务器时区调整时间；Debian 默认通常是 UTC，06:00 北京时间对应 UTC 22:00）：

```cron
0 22 * * * cd /root/172haoka-web && flock -n /tmp/haoka-sync.lock docker compose exec -T haoka-web python sync_once.py >> /root/haoka-sync.log 2>&1
```

查看日志：`tail -50 /root/haoka-sync.log`。

注意：这条通道同步的是号卡平台的商品数据。若在本机管理后台手动改过知识库文档（`kb_docs`），仍需把本机 `haoka.db` 传到服务器覆盖，否则知识库修改不会同步过去。

### 清理数据库里的宽带数据（一次性）

历史同步把宽带商品也写进了库（旧宽带通道 + 手机卡通道里名称带「单宽/包年/FTTR/融合」的商品）。本项目只做流量卡，手机卡同步现已自动丢弃宽带类商品，存量用脚本清掉：

```bash
docker compose exec -T haoka-web python prune_broadband.py          # 先看统计，不删
docker compose exec -T haoka-web python prune_broadband.py --yes    # 自动备份到 data/haoka-before-prune-<时间>.db 后删除
```

删除 products.category='宽带' 的商品及其详情、流量结构、变更记录、检索分块、FTS 与向量；手机卡/靓号和知识库文档不受影响。

### 去掉知识库里的宽带话术（一次性）

知识库文档「客户常见问题话术」里原本有一节「五、宽带」（写着"有，商品库里筛宽带就能看到"），顾客问宽带时 AI 会照答。商品清理后执行：

```bash
docker compose exec -T haoka-web python fix_kb_broadband.py          # 预览改动
docker compose exec -T haoka-web python fix_kb_broadband.py --yes    # 备份后改写并重建该文档分块、补向量
```

只改这一篇文档，把「五、宽带」改为"只做手机流量卡，没有宽带业务"，并去掉隐藏收费条目里的宽带安装费说明；顾客端提示词也已明确"没有宽带业务"。

### 顾客端体检（只读，随时可跑）

```bash
docker compose exec -T haoka-web python audit_customer.py
```

扫描商品库是否有宽带/非流量卡残留、顾客可见知识库块里有无宽带旧话术或内部敏感词、块/FTS/向量是否对齐、顾客端问宽带与佣金时的实际召回、榜单是否正常。输出末尾给出「需关注项」数量。

### 清空数据库从头重建（可选，一次性）

想彻底从干净状态重新拉一遍时用。会保留知识库文档（`kb_docs` 17 篇）和设置（`meta`），清空商品/详情/索引/日志，之后由同步重新生成：

```bash
docker compose exec -T haoka-web python rebuild_db.py --yes   # 自动备份到 data/haoka-before-rebuild-<时间>.db
docker compose exec -T haoka-web python fix_kb_broadband.py --yes   # 知识库宽带话术改新口径（可选）
docker compose exec -T haoka-web python sync_once.py          # 重新拉手机卡：商品 + 详情 + 分块 + 向量
docker compose exec -T haoka-web python audit_customer.py     # 体检，确认「需关注项：0」
```

整个流程约 3~5 分钟（取决于详情接口与向量接口速度）；期间页面最好别访问。

### 手动更新数据库（本机改过知识库时）

```bash
scp release/data/haoka.db root@<服务器IP>:~/172haoka-web/data/haoka.db.new
# 服务器：
cd ~/172haoka-web
docker compose stop haoka-web
rm -f data/haoka.db-wal data/haoka.db-shm
mv data/haoka.db data/haoka.db.bak.$(date +%F-%H%M)
mv data/haoka.db.new data/haoka.db
docker compose start haoka-web
```

## 本分支如何维护

本仓库的 **`web` 分支**是主项目 `main` 分支里 `release/` 的发布快照（独立历史，不含管理后台代码）。`main` 改动后，在本机执行：

```bash
./sync.sh                 # 默认从 ../haoka/release 同步
# 或指定路径
./sync.sh /path/to/haoka/release
git add -A && git commit -m "..." && git push
```

推送目标就是 `origin web`。服务器只需 `git pull` 再 `docker compose up -d --build` 即可更新。
