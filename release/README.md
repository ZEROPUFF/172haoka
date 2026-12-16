# 172号卡 · 只读问答服务（自包含发布目录）

这个目录就是**要传到服务器的全部内容**，不用再从项目其他地方拼文件。

```
release/
  install.sh              安装脚本（在本目录执行）
  cloud_app.py            只读入口：只挂 /api/ask + /api/rank + 静态页，后台接口一律 404
  index.html              用户页：智能问答 + 流量卡榜单
  echarts.min.js          本地 ECharts 库（地图渲染用，不依赖 CDN）
  china.json              本地中国省份轮廓 GeoJSON（不依赖外网）
  backend/app/            检索/问答实现 + 榜单 service/路由（rank.py）
  backend/config.json     模型 Key —— 上传前确认 embed Key 有效（不进 Git，服务器自留）
  backend/{schema.sql,requirements.txt}
  data/haoka.db           数据库快照（问答只读，不进 Git，单独同步）
```

> 安装时会在服务器生成 `frontend/dist/` 并放入 `index.html`、`echarts.min.js`、`china.json`，发布包里不再携带管理后台构建产物。

对外只暴露问答和榜单，设置/同步/知识库编辑/小红书接口全部不注册。

## 两个板块

- **智能问答**：顾客问答，固定对客话术（无代理商视角、不含佣金）。
- **流量卡榜单**：默认全国性价比 Top10（`每元流量 = data_gb / monthly_fee`）；点地图或选省份，显示该省能办的 Top10。榜单按禁发名单和专属地区精确筛选，排除加装包/年卡。接口 `GET /api/rank?province=山东`。

### 地图（本地离线，无需 Key）

榜单页的中国轮廓地图用 ECharts 渲染，库文件和省份 GeoJSON 都已放进本目录（`echarts.min.js`、`china.json`），**不依赖任何外网 CDN，也不申请地图 Key**。

- 点击省份轮廓或选择省份下拉，即可查看当地榜单；再次点击取消选中切回全国。
- 加载失败时自动降级为省份按钮网格，榜单功能不受影响。
- 换地图数据时，替换 `china.json` 即可（保持标准 GeoJSON 格式）；升级 ECharts 时替换 `echarts.min.js`。

## 用 GitHub 部署（推荐）

`release/` 的代码与静态资源已进仓库 <https://github.com/LittleCrabs/172haoka>。
**密钥和数据不进仓库**：`release/backend/config.json`、`release/data/haoka.db` 由服务器本地保存。

首次部署（服务器执行）：

```bash
git clone https://github.com/LittleCrabs/172haoka.git ~/172haoka
mkdir -p ~/172haoka/release/data
# 本机把密钥与数据库各传一次：
#   scp release/backend/config.json root@<服务器IP>:~/172haoka/release/backend/
#   scp release/data/haoka.db        root@<服务器IP>:~/172haoka/release/data/
cd ~/172haoka/release && bash install.sh
```

日常更新（服务器执行）：

```bash
cd ~/172haoka && git pull
cd release && bash install.sh
```

`git pull` 不会动服务器上的 `config.json` 和 `data/haoka.db`（已被忽略），数据库更新走下面的单独通道。

> 服务器没装 git：`apt-get update && apt-get install -y git`。
> 装到 `/opt/haoka`，建 venv、装依赖、注册 systemd 并启动，监听 `0.0.0.0:8123`。已有 `config.json` 不会覆盖。

## 备选：直接 scp 上传

本机执行（Key 已在 `backend/config.json` 里，上传前确认 embed Key 不是 401）：

```bash
scp -r release root@<服务器IP>:~/
```

服务器执行：

```bash
cd ~/release && bash install.sh
```

覆盖变量示例：

```bash
HAOKA_DIR=/root/haoka HAOKA_PORT=8123 PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
bash install.sh
```

Debian 报 venv 缺失：`apt-get update && apt-get install -y python3-venv`。
记得在云厂商控制台放行 8123 端口。

## 验证

```bash
curl http://127.0.0.1:8123/api/health                       # {"ok":true}
curl -X POST http://127.0.0.1:8123/api/ask \
  -H 'Content-Type: application/json' \
  -d '{"q":"天津 19元","dry_run":true}'                     # 返回 sources / prompt
curl 'http://127.0.0.1:8123/api/rank'                      # 全国性价比 Top10
curl 'http://127.0.0.1:8123/api/rank?province=山东'        # 山东可办 Top10
curl http://127.0.0.1:8123/api/settings                    # 404 = 后台没暴露
```

外部访问 `http://<服务器IP>:8123`。日志 `/opt/haoka/server.log`。

## 以后更新数据

本机同步完，把新的 `data/haoka.db` 覆盖进发布目录再传到服务器：

```bash
cp <新库> release/data/haoka.db
scp release/data/haoka.db root@<服务器IP>:~/172haoka/release/data/
# 服务器：
cp ~/172haoka/release/data/haoka.db /opt/haoka/data/haoka.db && systemctl restart haoka
```

用 scp 方式部署的，把 `~/172haoka/release` 换成 `~/release` 即可。

代码改了：提交并 `git push`，服务器 `cd ~/172haoka && git pull && cd release && bash install.sh`。

## 前提

- 这台机器只需能出网访问 DeepSeek / 硅基流动 API；上游商品同步没搬上来，数据仍在本机更新。
- 没有 HTTPS，问答内容明文传输。Key 在服务端配置里不会外泄，但要正式对外建议前面挂 Nginx + 证书。
