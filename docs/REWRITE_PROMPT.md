# 重构交接提示词 · LangChain + LangGraph 版

> 用途：把本项目从「手写 RAG」重构为「LangChain + LangGraph 编排」。
> 这份文件是给**执行重构的 AI**看的 brief，不是给人看的设计文档。
>
> **写法原则：约束优先于技术栈。** 选型它比你熟，但业务坑它一个都不知道。
> 所以下面 80% 的篇幅在写「必须保持不变的行为」，只有一小节讲用哪个库。

---

## 〇、最短可用版（赶时间就贴这段）

```
我要把一个已经跑通的号卡业务系统（FastAPI + SQLite + Vue3）重构成
LangChain + LangGraph。代码在 <项目根>，业务规格在 BUSINESS.md 和
docs/REWRITE_PROMPT.md，请先完整读这两个文件。

第一步不要写代码。请依次输出：
1. 用你自己的话复述「重构后必须保持不变的行为」，逐条注明你是从哪个
   文件哪一行确认的；
2. 指出 brief 里你认为矛盾、过时或不可实现的地方；
3. 你的 LangGraph 图设计（节点 / 状态字段 / 条件边），节点数不超过 8 个；
4. 你打算怎么证明新旧行为等价。

等我确认第 1、3、4 项之后再动手。禁止一次性重写整个项目。
```

> 为什么强制它先复述：这类迁移失败几乎都不是「不会用 LangChain」，
> 而是「以为自己懂了业务」。让它把理解写出来，你一眼就能看出跑偏在哪。

---

## 一、任务与边界

### 要做什么

把现有四类能力中的**检索与编排层**换成 LangChain，把**多步流程**换成 LangGraph：

| 保留不动 | 换成 LangChain / LangGraph |
|---|---|
| SQLite 表结构、FastAPI 路由、Vue 前端 | 分块、召回、重排、prompt 组装 |
| 商品同步、Playwright 浏览器操作 | 问答链路、小红书判定与生成链路 |
| 业务规则本身 | 规则的**执行方式** |

### 不做什么

- **不迁移数据库**。1343 个块不需要 Chroma / Weaviate / pgvector，上了只会让「单文件 db 可备份」这个优点消失。
- **不换业务规则**。重构的目标是行为等价，不是「顺手优化」。任何规则改动必须单独提，单独验收。
- **不做多租户 / 鉴权 / 部署上云**。这套东西是单机单用户工具，跑在 `127.0.0.1`。
- **不动小红书的风控参数**。见第四节 C 组。

### 运行环境

```
后端  FastAPI + uvicorn  127.0.0.1:8123   backend/.venv
前端  Vue3 + Element Plus 127.0.0.1:5173
数据  SQLite  data/haoka.db（单文件，直接备份即可）
模型  OpenAI 兼容协议（问答 + embedding 各自配置 base_url / model / api_key）
```

---

## 二、事实基线

重构前请核对这些数字，它们是验收的锚点：

| 项 | 当前值 | 查法 |
|---|---|---|
| 知识文档 | 17 篇 | `select count(*) from kb_docs` |
| 分块总数 | 1343 | `select count(*) from kb_chunks` |
| 其中商品块 | 1217 | `where source='product'` |
| 向量数 | 1343（应等于分块数，孤儿 0） | `select count(*) from embeddings` |
| 商品 | 1000 | `select count(*) from products` |
| 小红书回复记录 | 23 | `select count(*) from xhs_replies` |

**链路现状（必须逐条读完再动手）**

- `backend/app/services/chunks.py`（528 行）— 清洗、分块、标题层级、单篇重建
- `backend/app/services/retrieve.py`（223 行）— 约束抽取、商品 SQL、二元组 TF-IDF、向量、混合
- `backend/app/services/ask.py`（185 行）— 双视角 system prompt、上下文拼装、dry_run
- `backend/app/services/xhs.py`（526 行）— 五道闸判定、人格、合规生成、推荐卡
- `backend/app/services/llm.py` / `embed.py` — 全项目唯一模型出入口

---

## 三、不可变契约（核心，逐条对照）

> 每条都给「规则 / 容易做错的地方 / 怎么验」。
> **这 21 条是重构的验收清单，不是建议。**
> A 组 6 条（分块与索引）、B 组 4 条（商品检索）、C 组 4 条（问答）、D 组 7 条（小红书）。
> 每条都必须能在重构后的系统上验证通过，缺一条就是回归。

### A 组 · 分块与索引

**A1. 中文切分必须用中文标点作分隔符，块大小 500，重叠 0。**

```python
# 正确
RecursiveCharacterTextSplitter(
    chunk_size=500, chunk_overlap=0,
    separators=["\n## ", "\n### ", "\n# ", "\n\n", "。", "！", "？", "；", "\n", ""],
)
```

- 做错的后果：LangChain 默认 separators 是 `["\n\n", "\n", " ", ""]`，中文正文没有空格、常常整篇一段，于是**整篇被硬切成 500 字**，切点落在句子中间。
- 交付标准：任取一篇长文，逐块检查末尾字符必须是 `。！？；` 之一或标题。

**A2. 块尾的短标签行不能和正文拆开。**

如果一块的结尾是 `工信部投诉教程：` 这种「≤24 字、以冒号/逗号结尾、不含句末标点」的行，整组顺延到下一块开头。现有实现见 `chunks.py:_LABEL_TAIL_RE`。

- 做错的后果：标题留在上一块、正文进下一块，两块都检索不准。

**A3. 标题必须存完整层级路径，不能只存叶子。**

`heading` 字段的值是 `一、办卡与资料 / 办卡需要准备什么？`，不是 `办卡需要准备什么？`。

- 做错的后果：`MarkdownHeaderTextSplitter` 默认把父标题放在 `metadata` 里、正文只留叶子。必须手动把 metadata 里的各级标题拼回 `heading`，否则检索时「这属于哪一章」的语义全丢。
- 验收：`/api/kb` 页面任取一块，面包屑应显示两级以上。

**A4. 两字词必须能检索到。**

「佣金」「激活」「广电」「返佣」这类**两字词是最要紧的词**，必须能召回含它们的块。

- 做错的后果：SQLite FTS5 的 `trigram` 分词要求 token ≥3 字，两字词**必然 0 命中**。同理，`trigram` 引擎、`CharacterTextSplitter` 都不用。
- 正确选型：`BM25Retriever` + `jieba.lcut` 分词；或保留现有二元组 TF-IDF。
- 验收：分别搜这三个词，各自前 3 条必须真的含该词。

**A5. 重切必须同时删旧向量。**

任何「重新分块」动作之后，该篇的旧 `embeddings` 行必须删除并重算。

- 做错的后果：只重切不重算，语义检索**静默失效**——不报错，只是搜不到。这个 bug 在这个项目里真实发生过一次，查了很久。
- 验收：重切任意一篇后，`count(embeddings) == count(kb_chunks)`。

**A6. 商品块与知识块同库不同源，检索后要按商品去重。**

`source='product'` 的块如果对应的商品已经在【商品数据】里完整展示了，这些块只在 `heading='套餐详情'` 且数量 ≤3 时才保留，否则丢弃。

- 为什么：不分流的话，同一张卡会以「结构化行 + 若干文本块」两种形态重复占据上下文，挤掉真正的知识片段。

### B 组 · 商品检索

**B1. 「在杭州能办」= 排除禁发地区含杭州或浙江的卡。**

不是找名字里带「杭州」的卡。系统内置城市→省份映射（杭州→浙江），查询时两个词一起排除：

```sql
(p.disable_area IS NULL OR p.disable_area = ''
 OR (p.disable_area NOT LIKE '%杭州%' AND p.disable_area NOT LIKE '%浙江%'))
```

- 做错的后果：语义检索会把它当成「找杭州的卡」，返回一堆根本不能发杭州的卡。**这是最容易错的一条。**
- 验收：查「杭州能办的卡」，结果里每一条的 `disable_area` 都不含「杭州」「浙江」。

**B2. 手机卡与宽带的字段语义相反。**

| | 手机卡 | 宽带 |
|---|---|---|
| 地区字段 | `disable_area`（**禁发**） | `area`（**可办**） |
| 月租 `monthly_fee` | 参与数值筛选 | **必须跳过**（资费写在名字里：「600元/年」） |
| 流量 `data_gb` | 参与筛选 | **必须跳过** |
| 排序 | 佣金降序 | `LENGTH(area)` 升序，越短越精确 |

- 做错的后果：给宽带套 `monthly_fee <= 50`，结果直接筛成 0 条。

**B3. 两个链接绝对不能混用。**

| 字段 | 给谁 | 出现在哪 |
|---|---|---|
| `detail_url` | 代理商看详情 | 代理商视角、商品库页面 |
| `exclusive_url` | **客户下单（带推广码）** | 对客视角回答、小红书推荐卡记录 |

- 做错的后果：对客回答里放了 `detail_url`，客户下单**不算你的业绩**。这个错误不报错、页面看着正常，只影响收入。
- 验收：对客视角返回的每条 source，`detail_url` 字段的值必须是 `exclusive_url` 的内容。

**B4. 排序默认按佣金降序。**

用户说「便宜 / 越低越好 / 最省」才切月租升序；说了流量下限则按流量降序优先。

### C 组 · 问答

**C1. 两个视角的 system prompt 必须完整保留。**

| | 代理商 `agent` | 对客 `customer` |
|---|---|---|
| 上下文标题 | 【商品数据】【知识库片段】 | 【商品信息】【常见问题】 |
| 佣金 / 结算 / 下单限制 | 显示 | **一个字都不许出现** |
| 商品链接 | `detail_url` | `exclusive_url` |

原文在 `ask.py:SYSTEM_AGENT` / `SYSTEM_CUSTOMER`，**逐字搬运，不要改写、不要「优化措辞」**。

- 做错的后果：用 LangChain hub 里的通用 QA prompt 替换，会同时丢掉防幻觉三条、视角隔离、链接必附。

**C2. 防幻觉三条硬约束。**

1. 只依据上下文回答，资料没写就说「资料里没写」，不猜
2. 每条关键结论标来源（`（商品 P1）（知识库 K2）`）
3. 推荐商品必须原样附链接，一条都不能省

**C3. 多轮只做指代消解，绝不重写检索。**

历史 10 轮拼成 `【对话上文】` 塞进本轮 user message，检索**始终按本轮问题走**。

- 做错的后果：用 `create_history_aware_retriever` / `CondenseQuestionChain` 会把「这个/那个」先改写成一个新问题再检索，多调一次模型，且改写后的查询经常比原问题更差（把「还有便宜点的吗」改写成「有没有更便宜的手机卡」，丢了地区约束）。
- 验收：LangSmith trace 里一次问答**只有 1 次 LLM 调用**（不含 embedding）。

**C4. `dry_run` 必须保留。**

只拼上下文和 prompt、不调模型，返回 `prompt.system` / `prompt.user` 供人看「检索到底捞到了什么」。

- 用途：排查答非所问时，90% 的情况看一眼上下文就知道是召回错了还是模型编了。
- LangGraph 实现建议：`interrupt_before=["generate"]`，或 `if state["dry_run"]: return END`。

### D 组 · 小红书（最复杂，改动风险最高）

**D1. 五道闸的顺序不能变。**

```
① 有没有信号（六类人群信号，一条都没有 → 不回）
② 是不是别的事（医疗/金融/餐饮/招聘房产 且 无通讯锚点 → 无关）
③ 信号够不够硬（强信号单独成立；弱信号必须两类共现；软信号只加分）
④ 总分过阈值（默认 2）
⑤ 这个地区有没有在售卡可推（有地区但 0 张 → 不回）
```

- 做错的后果：顺序调换会改变判定结果。例如先判 ⑤ 后判 ②，医院帖的「办卡（就诊卡）」就会因为「杭州有卡可推」而被判为潜在客户。
- 阈值、六类信号、强弱级别都在设置页可改，**重构后必须仍可改、且能一键恢复默认**。

**D2. 合规红线写死在 prompt 里，不可删。**

- 严禁出现任何具体套餐名 / 卡品名
- 严禁附链接、详情页、购买地址
- 严禁提「去哪办」（官方App / 营业厅 / 正规渠道 / 找代理）
- 严禁提佣金、返佣、代理、分佣、后台、上游
- 只讲**一个**判断标准，讲完就停
- 40–120 字

**D3. 推荐卡只记后台，不进正文。**

回复正文不点名、不带链接（合规），但后台要记录「这条回复实际想推哪张卡」，取 `exclusive_url`。

- 选卡：取检索候选**第一名里第一个有 `exclusive_url` 的**，不另设权重（候选已排除禁发地区并按佣金/流量排序）。
- 存 6 个字段：`product_id / product_name / order_url / product_fee / product_data / product_operator`。

**D4. 同一帖子人格必须稳定。**

四种人格按 `post_id` 哈希选，同一个帖子永远同一个人格，避免看起来像模板。

**D5. 去重键两种，命中不调模型。**

有帖子 ID 用 `id:xxx`，没有用正文 sha1 的 `hash:xxx`。命中直接返回上次文案，**不消耗 token**。

**D6. `replied_at` 与 `delivered_at` 必须分开。**

`replied_at` = 生成了回复；`delivered_at` = 评论真的发出去了。试跑也会生成回复但不会发。

- 做错的后果：合并成一个字段，页面上会把试跑记录显示成「已发送」。

**D7. 机器人单实例靠数据库唯一索引，不靠内存变量。**

`bot_runs` 表 `(platform, state='running')` 唯一索引。后端重启后仍知道上一轮在不在跑。

- 做错的后果：存内存变量，重启即忘，可能同时拉起两个 Chrome，登录态互相踩。

---

## 四、目标架构

### 4.1 问答图

```python
class AskState(TypedDict):
    question: str
    audience: Literal["agent", "customer"]
    history: list[dict]          # [{q, a}]
    constraints: dict            # 运营商/月租上限/流量下限/品类/地区/排序
    products: list[dict]
    chunks: list[Document]       # metadata 必带 chunk_id/source/doc_id/heading
    context: str
    answer: str
    sources: list[dict]
    dry_run: bool
```

```
START → parse ─┬─(product_intent)─→ fetch_products → fetch_kb → prune ─┐
               └─(kb_only)────────→ fetch_kb ─────────────────────────┤
                                                                       ├→ assemble
                                                                       │     │
                                                    (dry_run) ─────────┴─→ END
                                                                             │
                                                                        generate → finalize → END
```

节点契约：

| 节点 | 输入 | 输出 | 硬性要求 |
|---|---|---|---|
| `parse` | question | constraints | **纯函数，不调模型**，用现有 `parse_constraints` |
| `fetch_products` | constraints | products | 参数化 SQL，`on_sale=1`，limit 6 |
| `fetch_kb` | question | chunks | 混合召回 k=6，向量 0.55 / 文本 0.45 |
| `prune` | products, chunks | chunks | 已展示商品的块只留 ≤3 条「套餐详情」 |
| `assemble` | 全部 | context | 标题随 audience 切换（见 C1） |
| `generate` | context, question | answer | 两条 system 原样，temperature 0.3 |
| `finalize` | answer, products, chunks | sources | P/K 编号与上下文严格对应 |

### 4.2 小红书图

```
START → scan ─→ judge ─┬─(不通过)──────────────────────────→ END
                       └─(通过)→ dedup ─┬─(命中缓存)→ replay → END
                                        └─(未命中)→ persona → pick_product
                                                      → generate ─┬─(dry)→ record → END
                                                                  └─(send)→ send → record → END
```

价值：**每个早退都是一条条件边**，运行日志天然结构化（对应现有 `xhs_events` 事件流），前端「最近事件」直接读节点流转即可。

浏览器操作（Playwright）**保持在节点外的独立模块**，不要在节点内部做重试——重试逻辑塞进图里会让状态机变形。

### 4.3 存储策略（重要）

**不要引入独立向量库。** 用 LangChain 的 `VectorStore` 抽象做一层薄封装，读写仍是 `embeddings` 表：

```python
class SqliteVecStore(VectorStore):
    def add_texts(self, texts, metadatas=None): ...      # INSERT INTO embeddings
    def similarity_search_by_vector(self, emb, k): ...    # 全表余弦，1343 行 <10ms
    def similarity_search(self, query, k): ...            # 调 embed_texts 再走上面
```

好处：拿到 LangChain 生态（`EnsembleRetriever`、`as_retriever()`、callback 观测），又不丢「单文件可备份」。等语料过万再换。

---

## 五、选型映射表（含陷阱）

| 现状 | 建议组件 | ⚠️ 陷阱 |
|---|---|---|
| `chunks.py` 分块 | `MarkdownHeaderTextSplitter` + `RecursiveCharacterTextSplitter` | 默认 separators 无中文标点 → 整篇硬切。MHT 会把父标题丢进 metadata，要手动拼回 `heading` |
| 二元组 TF-IDF | `BM25Retriever` | 默认按空格分词，中文全废。必须 `preprocess_func=jieba.lcut` |
| 向量 + 文本加权 | `EnsembleRetriever(weights=[0.55, 0.45], c=0)` | 默认是 RRF（按排名取倒数和），**不是加权分数**。`c=0` 才是加权求和 |
| `llm.py` urllib | `ChatOpenAI` | 不显式传 `api_key` 会去读 `OPENAI_API_KEY` 环境变量，串到别人的 key。必须显式传 base_url / model / api_key / timeout / max_retries |
| `embed.py` | `OpenAIEmbeddings(check_embedding_ctx_length=False)` | 某些兼容网关不接受 token 数组形式的 input，会 400 |
| `ask.py` 两段 system | `ChatPromptTemplate.from_messages([("system", ...), ...])` | 别用 hub 的 `rag-qa` 之类模板，防幻觉规则会被覆盖 |
| `parse_constraints` | 保留纯函数 | **不要改成 LLM 结构化抽取**。抽错是静默的，结果会悄悄变形，且每次调用多花 token、多一次不确定性 |
| 多轮 history | 直接拼 `HumanMessage` / `AIMessage` | 别用 `create_history_aware_retriever`（见 C3） |
| `dry_run` | `interrupt_before=["generate"]` 或条件边直返 | 用 interrupt 时注意 checkpointer 会持久化状态 |
| `llm.py` 流式 | `ChatOpenAI(streaming=True)` + `astream_events` | 前端现在吃的是纯 SSE 文本增量，改造时保持输出协议不变，前端零改动 |

---

## 六、实施顺序（禁止大爆炸重写）

每个阶段**独立可交付、独立可回滚**。上一阶段对拍不过，不许进下一阶段。

### 阶段 0 · 达成共识（不写代码）

产出：`docs/REWRITE_UNDERSTANDING.md`，内容 = 它对 21 条契约的复述 + 图设计 + 对拍方案。
你必须逐条确认。这一步花 20 分钟，能省掉后面两天。

### 阶段 1 · 只换检索层

范围：`chunks.py` → LangChain splitter；`retrieve.py` 的 `text_search` / `vector_search` / `hybrid` → BM25 + VecStore + Ensemble。
不动：表结构、FastAPI 路由、prompt、前端。

验收：20 条真实问题的召回结果对拍，`chunk_id` 重合率 ≥ 90%（方法见第七节）。

### 阶段 2 · 问答链路改图

范围：`ask.py` → `graph_ask.py`（StateGraph）。
prompt 逐字搬运，`build_context` 逻辑搬进 `assemble` 节点。

验收：
- 固定输入、`temperature=0`，新旧 sources 的 P/K 编号与 `chunk_id` 一一对应
- trace 里单次问答只有 1 次 LLM 调用
- `dry_run` 返回结构与旧接口**字段名完全一致**（前端不改）

### 阶段 3 · 小红书链路改图

范围：`xhs.py` 的判定 / 生成部分 → `graph_xhs.py`。Playwright 操作保留原模块。

验收：拿数据库里 23 条历史记录 + 手工挑 30 条非目标帖子，dry 跑，判定结果与旧实现一致率 ≥ 95%；不一致的逐条给出原因。

### 阶段 4 · 观测与增强（可选）

- 接 LangSmith，把 `dry_run` 的 trace 变成可回放
- 加 citation 校验节点（检查答案里的 P/K 编号是否都在 sources 里，缺则回退重生成）
- 加 self-RAG 式检索充分性判断（**只在证据明显不足时触发**，默认关闭，否则每次多一次模型调用）

---

## 七、怎么证明「行为等价」

**不要比对 answer 文本**——LLM 有随机性，比了只会得到「差不多」这种废话。
**要比对召回结果**，它是确定性的。

```python
# dev_tools/parity_ask.py（重构方需要写这个）
QUESTIONS = [
    # 必须覆盖这 8 类，各 2-3 条
    ("杭州能办的大流量卡",                 "地区 + 模糊流量"),
    ("移动 30 元以内的卡有哪些",           "运营商 + 预算"),
    ("有没有 100G 以上便宜的",             "流量 + 排序切换"),
    ("成都有宽带吗",                       "宽带分支（跳过数值筛选）"),
    ("广电飞花卡怎么样",                   "命名商品召回"),
    ("我的订单到哪了",                     "资料外 → 应走『去后台查』"),
    ("这个还有更便宜的吗",                 "多轮指代（需带 history）"),
    ("佣金怎么结算",                       "内部信息 → 对客视角必须不出现"),
]

def run_old(q, audience):
    r = requests.post(API + "/api/ask", json={"q": q, "audience": audience, "dry_run": True})
    return [(s["type"], s.get("title")) for s in r.json()["sources"]]

def run_new(q, audience):
    st = graph.invoke({"question": q, "audience": audience, "dry_run": True})
    return [(s["type"], s["title"]) for s in st["sources"]]
```

判定三条（全过才算等价）：

1. **商品集合**：`P*` 的 title 集合重合率 ≥ 90%
2. **知识块集合**：`K*` 对应的 `chunk_id` 集合重合率 ≥ 90%
3. **视角隔离**：对客视角下，answer 与 sources 里 grep 不到 `佣金|返佣|结算|代理|分佣|上游`

单条不一致时，必须能解释原因（是切分变了，还是召回权重变了），不能一句「语义相近」带过。

---

## 八、验收清单（可直接勾）

- [ ] 任一长文分块，块尾字符是 `。！？；` 或标题（无句中截断）
- [ ] `heading` 保留完整层级，`/api/kb` 面包屑 ≥2 级
- [ ] 搜「佣金」「激活」「广电」，前 3 条均真实含该词
- [ ] 重切任意一篇后，`count(embeddings) == count(kb_chunks)`
- [ ] 查「杭州能办的卡」，结果 `disable_area` 全不含杭州/浙江
- [ ] 查「成都宽带」，结果非空，且未套用月租/流量数值筛选
- [ ] 对客视角 sources 的链接字段 = `exclusive_url`（带推广码），不是 `detail_url`
- [ ] 对客视角 answer grep 不到内部词汇
- [ ] 推荐 N 张卡就附 N 条链接，一条不少
- [ ] 一次问答 LLM 调用次数 = 1
- [ ] `dry_run` 不产生任何 LLM 调用（看 trace）
- [ ] 小红书 53 条样本 dry 跑，判定一致率 ≥ 95%
- [ ] 同一 `post_id` 两次生成，人格相同
- [ ] 同帖第二次调用命中缓存，不消耗 token
- [ ] 试跑记录 `delivered_at IS NULL`，界面上不显示「已发送」
- [ ] 前端所有页面零改动即可跑通（接口字段名不变是硬指标）

---

## 九、明确禁止

1. 禁止一次性重写。必须按第六节分阶段，每阶段对拍。
2. 禁止改表结构（新增字段可，改名/删列不可）。
3. 禁止把 1343 块迁到 Chroma / Weaviate / pgvector。
4. 禁止使用默认 splitter / 默认 retriever / hub 上的通用 QA prompt。
5. 禁止把 `parse_constraints` 换成 LLM 抽取。
6. 禁止合并 `replied_at` 与 `delivered_at`。
7. 禁止让 LLM 生成 SQL 去查商品（注入风险 + 结果不可复现）。
8. 禁止在阶段 1–3 里「顺手优化」任何业务规则。发现了问题记进 `docs/TODO.md`，不要当场改。
9. 禁止改动小红书风控参数（`refresh_every` / `max_scan` / `max_minutes` 的默认值与下限）。2026-11-03 已经因为把 `refresh_every` 压到 3 触发过平台「AI 自动浏览」预警。
10. 禁止把 `api_key` / 密码 / `data/haoka.db` 提交进 git。`.gitignore` 已覆盖，别用 `git add -f`。

---

## 十、重构方需要先读的东西

| 顺序 | 文件 | 读什么 |
|---|---|---|
| 1 | `BUSINESS.md` | 业务规则与设计取舍（为什么跟常规做法不一样） |
| 2 | `docs/REWRITE_PROMPT.md` | 本文，21 条契约 |
| 3 | `backend/app/services/retrieve.py` | 约束抽取、二元组、混合权重的**具体数值** |
| 4 | `backend/app/services/ask.py` | 两段 system prompt 原文、上下文拼装顺序 |
| 5 | `backend/app/services/chunks.py` | 清洗三道闸、`_split_long`、`_LABEL_TAIL_RE`、标题栈 |
| 6 | `backend/app/services/xhs.py` | 五道闸、六类信号权重、合规红线 |

读完之后，第一件事是写阶段 0 的理解文档，不是写代码。
