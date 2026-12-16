"""把商品行 + 知识库文档转成检索用文本块，写入 kb_chunks 与 FTS 索引。

一行商品 = 一个 chunk，不拆碎（套餐信息拆开就失去意义）。
只索引在售（on_sale=1）商品：下架卡留在库里是为了看历史订单，但它们不该
占用检索的 top-k，更不该被 AI 当成「还能办」推荐出去。

两条维护路径：
  rebuild()           人工「重建分块」：全表重切，正文没变的块沿用旧向量；
  rebuild_products()  商品同步后自动跑：只增删/更新商品块，知识库文档不动。
两者共用 _product_chunk_specs()，避免规则各写一份慢慢漂移。
"""
import datetime as dt
import json
import re
from .. import database
from . import specs

PRODUCT_ROWID_BASE = 1000000
KB_ROWID_BASE = 2000000

AGENT_ONLY_SECTIONS = {"温馨提示"}
CUSTOMER_SECTIONS = ["产品套餐", "主套餐", "套外资费", "优惠详情", "合约期",
                     "快递方式", "激活方式", "充值链接", "办卡年龄",
                     "不发货地区", "定向范围", "复机及注销方式"]

HARD_TERMS = ("佣金", "结算", "分佣", "抽成", "返佣", "提现", "上级", "下级",
              "二次包装", "套取")
SOFT_TERMS = ("代理", "后台", "上游")
AGENT_VOICE = ("代理看的版本", "给直属代理", "很多代理", "代理可以", "代理把",
               "代理需要", "代理们", "跟客户讲", "怎么跟客户", "让代理")


# ---------------- 文本清洗 ----------------
# 上游有三个来源会往正文里塞脏东西，全都在没有提示的情况下污染了阅读体验：
#   1. H5 详情页抓取：&nbsp; 与 \x03（原站拿 ETX 当有序列表的换行标记）
#   2. 语雀导出：零宽字符、三四层连续空行
#   3. 截图 OCR：一行一个标签（"已签收 / 查看物流 / 订单详情"），
#      直接按行渲染会竖排成一列，看上去像排版坏了
# 清洗放在入库前做，历史数据用 clean_existing() 就地重刷，不动向量。

_ETX_RE = re.compile(r"\x03")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_ZW_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
_MANY_NL_RE = re.compile(r"\n{3,}")
_ENTITY_RE = re.compile(r"&(#\d{1,6}|#x[0-9a-fA-F]{1,6}|[a-zA-Z]{2,8});")

_ENTITY_MAP = {
    "nbsp": " ", "ensp": " ", "emsp": " ", "thinsp": " ", "amp": "&",
    "lt": "<", "gt": ">", "quot": '"', "apos": "'", "middot": "·",
    "hellip": "…", "mdash": "—", "ndash": "–", "times": "x",
    "ldquo": "“", "rdquo": "”", "lsquo": "‘", "rsquo": "’",
}

FRAG_MAX = 14   # 短于这个长度、又不在列表里的行，视为 OCR / 布局碎片
FRAG_AVG = 20   # 整段平均行长低于这个数才做合并，正常段落一律不动
_LIST_HEAD_RE = re.compile(
    r"^\s*(?:\d{1,2}\s*[.、．)）]|[一二三四五六七八九十]{1,2}\s*[、.]"
    r"|[·•▪▫◦*+\-–—]|[（(]\s*\d{1,2}\s*[)）])")
# 「商品名称：xxx」「归属地：xx」这种字段行是刻意一行一个的，合并会毁掉结构
_KV_HEAD_RE = re.compile(r"^([^：:\n]{2,10})[：:]")
_SENT_END = "。！？，；、：.!?,;:"


def _is_frag_line(s):
    """这一行像不像截图 OCR / 布局抖动切出来的碎片。"""
    s = (s or "").strip()
    if not s or len(s) > FRAG_MAX:
        return False
    if _LIST_HEAD_RE.match(s):
        return False                      # 有序条目自带层级，合并就没了
    m = _KV_HEAD_RE.match(s)
    # 「商品名称：xx」是真字段行；「15:54」只是长得像，冒号前面没有中文就不算
    if m and re.search(r"[\u4e00-\u9fa5]", m.group(1)):
        return False
    if s[-1] in _SENT_END:
        return False                      # 以标点收尾的是正常句子
    return True


def _entity(m):
    key = m.group(1)
    if key.startswith("#"):
        try:
            cp = int(key[2:], 16) if key[1:2].lower() == "x" else int(key[1:])
        except ValueError:
            return ""
        return chr(cp) if 31 < cp < 0x10000 else ""
    return _ENTITY_MAP.get(key.lower(), m.group(0))


def _merge_fragments(text):
    """把被 OCR / 布局切碎的短行用 · 拼成一行。

    逐行扫，连续 ≥3 个碎片行合成一行；碎片组内部的空行一并吃掉（OCR 出来的
    碎片经常被空行隔开，按「空行分块」判断会漏掉这些，页面上照样竖排一列）。

    三个不合并的前提（宁可留着让人自己删，也别把结构搞乱）：
      1. 连续不足 3 行——两个短行可能只是恰好都短
      2. 以标点收尾——正常句子会有 。！？，；
      3. 有序条目、「字段：值」、超长行——它们自带层级
    """
    out, run = [], []
    blanks = 0

    def flush():
        nonlocal blanks
        if run:
            if len(run) >= 3:
                out.append(" · ".join(run))
            else:
                out.extend(run)
            run.clear()
        if blanks:
            out.append("")       # 碎片组后面的段间距要还给下一段
            blanks = 0

    for raw in text.split("\n"):
        s = raw.strip()
        if not s:
            if run:
                blanks += 1      # 组内空行先攒着，合并后丢弃
            else:
                out.append("")
            continue
        if _is_frag_line(s):
            run.append(s)
            continue
        flush()
        out.append(s)
    flush()
    return _MANY_NL_RE.sub("\n\n", "\n".join(out))


def clean_text(text):
    """统一清洗一段正文。幂等：同一段文本清洗多次结果不变。"""
    if not text:
        return ""
    s = str(text).replace("\r\n", "\n").replace("\r", "\n")
    s = _ETX_RE.sub("\n", s)                 # ETX 还原成它本来代表的换行
    s = _ZW_RE.sub("", s)
    s = s.replace("\xa0", " ")
    s = _ENTITY_RE.sub(_entity, s)
    s = _CTRL_RE.sub("", s)                  # 剩下的控制字符没有语义
    s = "\n".join(l.strip() for l in s.split("\n"))
    s = _MANY_NL_RE.sub("\n\n", s)
    return _merge_fragments(s).strip()


def is_internal(seg):
    if any(t in seg for t in HARD_TERMS):
        return True
    if any(t in seg for t in AGENT_VOICE):
        return True
    return sum(1 for t in SOFT_TERMS if t in seg) >= 2


def sanitize_shared(text):
    kept, dropped = [], 0
    for seg in re.split(r"(?<=[。！？!?\n])", text):
        if not seg.strip():
            continue
        if is_internal(seg):
            dropped += 1
            continue
        kept.append(seg)
    return "".join(kept).strip(), dropped


def load_details(conn):
    try:
        rows = conn.execute("SELECT product_id, sections FROM product_details").fetchall()
    except Exception:
        return {}
    out = {}
    for r in rows:
        try:
            out[r["product_id"]] = json.loads(r["sections"] or "{}")
        except Exception:
            continue
    return out


def detail_text(secs):
    lines = []
    for k in CUSTOMER_SECTIONS:
        v = clean_text(secs.get(k) or "")
        if not v or v in ("无", "暂无"):
            continue
        # 详情里一个区块只占一行，段内换行压成空格，避免把整块撑成十几行
        lines.append("%s：%s" % (k, " ".join(v.split("\n"))))
    return "\n".join(lines)


def product_text(r, secs=None):
    parts = ["商品名称：%s" % r["product_name"]]
    meta = ["运营商：%s" % (r["operator"] or "未知"), "类型：%s" % (r["category"] or "手机卡")]
    if r["monthly_fee"] is not None:
        meta.append("月租：%s元/月" % r["monthly_fee"])
    if r["data_gb"] is not None:
        meta.append("流量：%sG" % r["data_gb"])
    if r["voice_min"] is not None:
        meta.append("通话：%s分钟" % r["voice_min"])
    parts.append(" | ".join(meta))
    if r["area_read"] or r["area"]:
        parts.append("归属地：%s" % (r["area_read"] or r["area"]))
    if r["disable_area"]:
        parts.append("禁发地区：%s" % r["disable_area"])
    if r["age_min"] and r["age_max"]:
        parts.append("年龄要求：%s-%s周岁" % (r["age_min"], r["age_max"]))
    if r["keywords"]:
        parts.append("卖点：%s" % r["keywords"])
    parts.append("当前状态：%s" % ("在售" if r["on_sale"] else "已下架"))
    return "\n".join(parts)


CHUNK_SIZE = 500
CHUNK_OVERLAP = 80

SECTION_RE = re.compile(
    r"^\s*(?:\d{1,2}\s*、"
    r"|第[一二三四五六七八九十百]+\s*[、.．章节步种部分]"
    r"|[一二三四五六七八九十]+\s*、)")


def looks_like_heading(line):
    s = line.strip()
    if not s or len(s) > 26 or len(s) < 4:
        return False
    if s.count("X") >= 2 or sum(c.isdigit() for c in s) > 3:
        return False
    if not re.search(r"[\u4e00-\u9fa5]", s):
        return False
    if s[-1] in "。，；：！？,;、":
        return False
    return bool(SECTION_RE.match(s))


def split_kb(text, size=CHUNK_SIZE, overlap=CHUNK_OVERLAP):
    lines = text.split("\n")
    if any(l.lstrip().startswith("#") for l in lines):
        return _split_md(lines, size)
    return _split_para(text, size, overlap)


# 句末标点后面切开，保留标点本身
_SENT_RE = re.compile(r"(?<=[。！？；!?;])")
# 块尾的「小标题行」「模板块头」：短、且以冒号或逗号收尾，属于下一句的开头
_LABEL_TAIL_RE = re.compile(r"^[^。！？；\n]{1,24}[：:，,]$")


def _sentences(p):
    return [s for s in _SENT_RE.split(p) if s]


def _split_long(p, size):
    """把一个超过 size 的段落按句子边界拆成多块。

    原来的做法是「整段塞进一块 + 末尾复制 overlap 字凑第二块」：656 字的文档
    只有一段、没有换行，于是 seq0 是整篇 633 字，seq1 是从句子中间开始的 80
    字残尾（「非常不合理的，…」）。既重复又难读，检索还会把同一段返回两次。

    现在按句切：每块尽量接近 size 但一定落在句号之后；单句本身就超长（没有
    标点的长串）才硬切。
    """
    out, cur = [], ""
    for s in _sentences(p):
        while len(s) > size:            # 单句超长，先硬切走一块
            if cur:
                out.append(cur)
                cur = ""
            out.append(s[:size])
            s = s[size:]
        if cur and len(cur) + len(s) > size:
            out.append(cur)
            cur = s
        else:
            cur += s
    if cur.strip():
        out.append(cur)
    return [x for x in out if x.strip()]


def _split_md(lines, size):
    """按 markdown 标题切块，heading 保留完整层级路径。

    标题原来是 `s.lstrip("#")` 一把抓，`## 一、办卡与资料` 和它下面的
    `### 办卡需要准备什么？` 只剩最后一级。检索时模型只看到「办卡需要准备
    什么？」，不知道属于哪个章节；改成「一、办卡与资料 / 办卡需要准备什么？」。
    """
    chunks, cur = [], []
    stack = {}                     # 标题层级 -> 文本

    def heading_path():
        levels = sorted(stack)
        if not levels:
            return ""
        # 每一级都要带上。原来这里是「有二级就从二级开始拼」，理由是「一级标题
        # 通常就是整篇的名字」——但那只对「导入时已经把 # 第一行剥成标题」的
        # 外挂 md 成立。手写正文里 `# 第一节` 和 `## 方法一` 是父子关系，丢掉
        # 一级就只剩「方法一」，看不出属于哪一节。
        return " / ".join(stack[lv] for lv in levels)

    def flush():
        body = "\n".join(cur).strip()
        if body:
            chunks.append((heading_path(), body))
        cur.clear()

    for l in lines:
        s = l.strip()
        if not s:
            continue
        if s.startswith("#"):
            flush()
            level = len(s) - len(s.lstrip("#"))
            stack[level] = s.lstrip("#").strip()
            for deeper in [k for k in stack if k > level]:   # 换章节时丢掉更深的标题
                del stack[deeper]
            continue
        for piece in (_split_long(s, size) if len(s) > size else [s]):
            cur.append(piece)
            if len("\n".join(cur)) >= size:
                flush()
    flush()
    return chunks


def _split_para(text, size, overlap):
    """按段落/句子边界切分。overlap 参数保留只为兼容调用方。

    以前是「累加到 ≥size 就切，再复制末尾 overlap 个字当作下一块开头」：切点
    落在句子中间，第二块开头是上一块的残尾。现在既然每块都落在句号之后，就
    不需要字符级重叠了——重叠只会让同一段话在检索结果里出现两次。
    """
    paras = [p.strip() for p in re.split(r"\n+", text) if p.strip()]
    chunks, cur, heading = [], [], ""
    spill = []         # 被挤到下一块开头的行（块尾的小标题 / 模板块头）

    def flush():
        items = list(cur)
        # 「工信部投诉教程：/申诉内容模版：/涉及手机号：xxx，」这种块头留在上一块
        # 尾部，下一块就从半句话开始，读起来很怪。整组挪到下一块去。
        while len(items) > 1 and _LABEL_TAIL_RE.match(items[-1].strip()):
            spill.insert(0, items.pop())
        body = "\n".join(items).strip()
        if body:
            chunks.append((heading, body))
        cur.clear()

    for p in paras:
        if looks_like_heading(p):
            flush()
            heading = p
            cur.extend(spill)
            spill.clear()
            continue
        for piece in (_split_long(p, size) if len(p) > size else [p]):
            if cur and len("\n".join(cur)) + len(piece) > size:
                flush()
                cur.extend(spill)
                spill.clear()
            cur.append(piece)
    if spill:                      # 整篇就剩几行块头，别丢
        cur.extend(spill)
        spill.clear()
    body = "\n".join(cur).strip()
    if body and (heading and len(body) > 8 or len(body) > 20):
        chunks.append((heading, body))
    return chunks


def _product_chunk_specs(conn, ts):
    """全部商品应该生成的检索块（单一真源，含已下架卡的历史资料）。

    一个商品最多三块：商品信息 / 套餐详情 / 平台规则提醒。FTS 的 rowid 按
    product_id 落在固定区段，重建时不会和知识库文档的区段撞车。

    这里不按 on_sale 过滤：客户会问「之前办的那张卡合约期多久」「老卡还能
    用吗」，商品行和详情都在库里，没理由不让人查。是否参与本轮召回、以及
    「已下架不可新办」的标注，由 retrieve / ask 通过 JOIN products.on_sale
    动态判断 —— 状态不写进块正文，卡上下架时就不必重算向量。
    """
    details = load_details(conn)
    out = []
    for r in conn.execute("SELECT * FROM products ORDER BY on_sale DESC, product_id").fetchall():
        pid = int(r["product_id"])
        cid = "product:%s" % r["product_id"]
        secs = details.get(r["product_id"]) or {}
        base = {"source": "product", "doc_id": str(r["product_id"]),
                "title": r["product_name"], "created_at": ts}
        out.append({**base, "chunk_id": cid, "fts_rowid": PRODUCT_ROWID_BASE + pid,
                    "audience": "shared", "heading": "商品信息", "seq": 0,
                    "text": product_text(r), "fts_title": r["product_name"]})

        dtext = detail_text(secs)
        if dtext:
            out.append({**base, "chunk_id": cid + ":detail", "fts_rowid": 1400000 + pid,
                        "audience": "shared", "heading": "套餐详情", "seq": 2,
                        "text": dtext,
                        "fts_title": "%s 套餐详情" % r["product_name"]})

        note = (secs.get("温馨提示") or "").strip()
        if note and note not in ("无", "暂无"):
            ntxt = "平台规则提醒（%s）：%s" % (r["product_name"], note.replace("\n", " "))
            out.append({**base, "chunk_id": cid + ":note", "fts_rowid": 1500000 + pid,
                        "audience": "agent", "heading": "平台规则提醒", "seq": 1,
                        "text": ntxt, "fts_title": r["product_name"]})
    return out


def _insert_chunk(conn, s):
    """写入（或覆盖）一个商品块 + 它的 FTS 行。"""
    conn.execute(
        "INSERT OR REPLACE INTO kb_chunks(chunk_id, source, doc_id, audience, title, heading, seq, text, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (s["chunk_id"], s["source"], s["doc_id"], s["audience"], s["title"],
         s["heading"], s["seq"], s["text"], s["created_at"]))
    # FTS5 虚拟表上 REPLACE 的语义不直观，先按 chunk_id 删行再用固定 rowid 插入
    conn.execute("DELETE FROM kb_fts WHERE chunk_id=?", (s["chunk_id"],))
    conn.execute("INSERT INTO kb_fts(rowid, chunk_id, title, text) VALUES (?,?,?,?)",
                 (s["fts_rowid"], s["chunk_id"], s["fts_title"], s["text"]))


def _drop_stale_vectors(conn, old_texts):
    """删掉不再有效的向量：块没了、正文改了、或换了向量模型。

    以前 rebuild() 一刀 DELETE FROM embeddings，之后要重算近两千条；某批限流
    失败就整表空着。现在只清理真正失效的，正文一字未改的块继续用旧向量。
    """
    from .. import config
    model = config.embed_cfg().get("model", "BAAI/bge-m3")
    new_texts = {r["chunk_id"]: r["text"] for r in
                 conn.execute("SELECT chunk_id, text FROM kb_chunks")}
    rows = conn.execute("SELECT chunk_id, model FROM embeddings").fetchall()
    stale = [r["chunk_id"] for r in rows
             if r["chunk_id"] not in new_texts
             or new_texts[r["chunk_id"]] != old_texts.get(r["chunk_id"])
             or (r["model"] or "") != model]
    if stale:
        conn.executemany("DELETE FROM embeddings WHERE chunk_id=?", [(c,) for c in stale])
        conn.commit()
    return len(stale)


def rebuild(conn=None):
    own = conn is None
    conn = conn or database.get_conn()
    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # 先记下旧正文，重建后据此保留仍然有效的向量（见 _drop_stale_vectors）
    old_texts = {r["chunk_id"]: r["text"] for r in
                 conn.execute("SELECT chunk_id, text FROM kb_chunks")}

    conn.execute("DELETE FROM kb_fts")
    conn.execute("DELETE FROM kb_chunks")
    # 注意：这里不再 DELETE FROM embeddings

    prod_specs = _product_chunk_specs(conn, ts)
    for s in prod_specs:
        _insert_chunk(conn, s)
    n_prod = sum(1 for s in prod_specs if s["heading"] == "商品信息")

    n_kb = 0
    dropped_total = 0
    for d in conn.execute("SELECT * FROM kb_docs ORDER BY doc_id").fetchall():
        aud = d["audience"] or "agent"
        for seq, (heading, body) in enumerate(split_kb(clean_text(d["content"] or ""))):
            cid = "kb:%s:%d" % (d["doc_id"], seq)
            txt = "%s\n%s" % (heading, body) if heading else body
            if aud != "agent":
                txt, dropped = sanitize_shared(txt)
                dropped_total += dropped
                if len(txt.strip()) < 30:
                    continue
            conn.execute(
                "INSERT INTO kb_chunks(chunk_id, source, doc_id, audience, title, heading, seq, text, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (cid, "kb", d["doc_id"], aud, d["title"], heading, seq, txt, ts))
            conn.execute("INSERT INTO kb_fts(rowid, chunk_id, title, text) VALUES (?,?,?,?)",
                         (KB_ROWID_BASE + n_kb, cid, "%s %s" % (d["title"] or "", heading), txt))
            n_kb += 1

    conn.commit()
    dist = dict(conn.execute("SELECT audience, count(*) FROM kb_chunks GROUP BY audience").fetchall())
    dropped_vectors = _drop_stale_vectors(conn, old_texts)

    # 顺手重算流量结构
    specs.rebuild(conn)

    if own:
        conn.close()
    return {"products": n_prod, "kb_chunks": n_kb, "audience_dist": dist,
            "dropped_internal_sentences": dropped_total, "dropped_vectors": dropped_vectors}


def rebuild_products(conn=None):
    """商品同步后维护检索索引：只动商品块，知识库文档与它的向量原样保留。

    按 chunk_id + 正文做 diff：新增/改动的块重插并删旧向量，商品从库里彻底
    消失的块连同向量一起清掉，正文没变的一律不动（也就不用重算向量）。

    注意「下架」不等于「删除」：下架卡的块继续留在索引里作为历史资料，只是
    默认召回由 retrieve._LIVE_WHERE 挡住，只有客户问存量/历史时才放开。
    所以这里不会因为 on_sale 变 0 就删块，也就不会白白重算上千条向量。
    """
    own = conn is None
    conn = conn or database.get_conn()
    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    desired = {s["chunk_id"]: s for s in _product_chunk_specs(conn, ts)}
    old = {r["chunk_id"]: r["text"] for r in
           conn.execute("SELECT chunk_id, text FROM kb_chunks WHERE source='product'")}
    added = set(desired) - set(old)
    removed = set(old) - set(desired)
    changed = {cid for cid in set(desired) & set(old) if old[cid] != desired[cid]["text"]}

    for cid in removed:
        conn.execute("DELETE FROM kb_fts WHERE chunk_id=?", (cid,))
        conn.execute("DELETE FROM embeddings WHERE chunk_id=?", (cid,))
        conn.execute("DELETE FROM kb_chunks WHERE chunk_id=?", (cid,))
    for cid in added | changed:
        _insert_chunk(conn, desired[cid])
        if cid in changed:
            conn.execute("DELETE FROM embeddings WHERE chunk_id=?", (cid,))

    conn.commit()
    if own:
        conn.close()
    return {"added": len(added), "updated": len(changed), "removed": len(removed),
            "kept": len(set(desired) & set(old)) - len(changed), "total": len(desired)}


def rebuild_one(doc_id, conn=None):
    """只重建一篇文档的分块（页面上编辑保存后调用）。

    为什么不直接调 rebuild()：那个是全表重建，会清空 embeddings 却不重算向量，
    向量检索会静默失效。这里只删这一篇的 chunk + 向量，保存接口随后调
    embed.run() 增量补齐，几百篇文档改一篇不用等整表跑完。
    """
    own = conn is None
    conn = conn or database.get_conn()
    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    d = conn.execute("SELECT * FROM kb_docs WHERE doc_id=?", (doc_id,)).fetchone()
    if not d:
        if own:
            conn.close()
        return {"ok": False, "reason": "文档不存在"}

    olds = [r[0] for r in conn.execute(
        "SELECT chunk_id FROM kb_chunks WHERE source='kb' AND doc_id=?", (doc_id,))]
    for cid in olds:
        conn.execute("DELETE FROM kb_fts WHERE chunk_id=?", (cid,))
        conn.execute("DELETE FROM embeddings WHERE chunk_id=?", (cid,))
    conn.execute("DELETE FROM kb_chunks WHERE source='kb' AND doc_id=?", (doc_id,))

    # 新行号接在全表现有最大值后面：商品分块占了几个固定区段（PRODUCT_ROWID_BASE 等），
    # 直接复用序号会撞。
    rowid = conn.execute("SELECT IFNULL(max(rowid),0) FROM kb_fts").fetchone()[0] + 1
    aud = d["audience"] or "agent"
    n = 0
    dropped = 0
    for seq, (heading, body) in enumerate(split_kb(clean_text(d["content"] or ""))):
        cid = "kb:%s:%d" % (doc_id, seq)
        txt = "%s\n%s" % (heading, body) if heading else body
        if aud != "agent":
            txt, dr = sanitize_shared(txt)
            dropped += dr
            if len(txt.strip()) < 30:
                continue
        conn.execute(
            "INSERT INTO kb_chunks(chunk_id, source, doc_id, audience, title, heading, seq, text, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (cid, "kb", doc_id, aud, d["title"], heading, seq, txt, ts))
        conn.execute("INSERT INTO kb_fts(rowid, chunk_id, title, text) VALUES (?,?,?,?)",
                     (rowid, cid, "%s %s" % (d["title"] or "", heading), txt))
        rowid += 1
        n += 1
    conn.commit()
    if own:
        conn.close()
    return {"ok": True, "doc_id": doc_id, "chunks": n, "before": len(olds), "dropped": dropped}


def clean_existing(conn=None, dry_run=False):
    """就地清洗已有 chunk 的正文，不动 embeddings。

    与 rebuild 的区别：rebuild 会清空整张表并重建，embeddings 表也跟着清掉、
    而重建后不会自动重算向量，向量检索会静默失效。清洗只是把一个字段的
    脏字符换掉，向量本身照旧可用，所以单独走这条路。
    """
    own = conn is None
    conn = conn or database.get_conn()
    rows = conn.execute("SELECT chunk_id, text FROM kb_chunks").fetchall()
    changed, saved = [], 0
    for r in rows:
        old = r["text"] or ""
        new = clean_text(old)
        if new == old:
            continue
        changed.append({"chunk_id": r["chunk_id"],
                        "before": len(old), "after": len(new)})
        if dry_run:
            continue
        conn.execute("UPDATE kb_chunks SET text=? WHERE chunk_id=?", (new, r["chunk_id"]))
        # FTS 里存的也是同一段正文，两份必须一起改，否则检索命中的
        # 还是旧文本，页面上看是干净的、搜出来却是脏的
        try:
            conn.execute("UPDATE kb_fts SET text=? WHERE chunk_id=?", (new, r["chunk_id"]))
        except Exception:
            saved += 1  # 计数只为排查，FTS 更新失败不影响正文
    if not dry_run:
        conn.commit()
    if own:
        conn.close()
    return {"total": len(rows), "changed": len(changed),
            "fts_update_failed": saved, "sample": changed[:10]}


def refresh_after_sync(changed_ids=None):
    """商品同步完成后的固定收尾：抓详情 → 刷新商品分块 → 增量补向量。

    顺序不能反：product_details 是分块的数据源之一，先写详情再重建商品块，
    「套餐详情」里才会带上合约期/套外资费这些字段。

    同步本身写的是 products 表；检索用的是 kb_chunks / embeddings。以前两者
    之间没有这一步，于是「新同步的卡 AI 找不到」只能靠人工去点「重建分块」。
    这里做成同步的一部分，且失败不抛异常：详情接口或向量服务限流都不该让
    已经成功的同步变成前端报错，如实把结果带回去由界面提示即可。
    """
    from . import details, embed
    try:
        print("[收尾] 补抓商品详情…", flush=True)
        out = {"details": details.refresh(changed_ids=changed_ids)}
        print("[收尾] 补详情完成：%s" % out["details"], flush=True)
    except Exception as e:
        out = {"details": {"error": str(e)[:300]}}
        print("[收尾] 补详情出错：%s" % e, flush=True)
    try:
        print("[收尾] 重建商品分块…", flush=True)
        out["index"] = rebuild_products()
    except Exception as e:
        out["index"] = {"error": str(e)[:300]}
        print("[收尾] 重建分块出错：%s" % e, flush=True)
    if not embed.enabled():
        out["embed"] = {"skipped": "未配置向量模型"}
        return out
    try:
        print("[收尾] 增量补向量…", flush=True)
        out["embed"] = embed.run()
        print("[收尾] 向量完成：%s" % out["embed"], flush=True)
    except Exception as e:
        out["embed"] = {"error": str(e)[:300]}
        print("[收尾] 补向量出错：%s" % e, flush=True)
    return out


def _cloud_publish():
    """同步收尾的最后一环：把问答数据快照推到 Cloudflare。

    没配 r2.env 就是没启用云端部署，静默跳过。配了但推送失败要明确报出来——
    否则本机同步成功、云端还在用旧数据，使用者根本不知道。
    """
    from pathlib import Path
    cloud_env = Path(__file__).resolve().parents[2] / "cloudflare" / "r2.env"
    if not cloud_env.exists():
        return {"skipped": "未启用云端（无 cloudflare/r2.env）"}
    import subprocess
    import sys
    script = Path(__file__).resolve().parents[2] / "cloudflare" / "publish_snapshot.py"
    try:
        p = subprocess.run(
            [sys.executable, str(script)], capture_output=True, text=True,
            timeout=300, encoding="utf-8", errors="replace")
        if p.returncode != 0:
            return {"error": (p.stderr or p.stdout or "").strip()[:500]}
        tail = [ln for ln in (p.stdout or "").splitlines() if ln.strip()][-3:]
        return {"ok": True, "detail": " / ".join(tail)[:400]}
    except Exception as e:
        return {"error": str(e)[:300]}


def safe_refresh_after_sync(changed_ids=None):
    """给同步入口用的兜底包装：索引刷新整个挂了也不能吞掉同步成功的结果。"""
    try:
        out = refresh_after_sync(changed_ids=changed_ids)
        out["cloud"] = _cloud_publish()
        return out
    except Exception as e:
        return {"error": str(e)[:300]}


def refresh_details(changed_ids=None, backfill=True, limit=None):
    """给手动「补抓详情」入口用：抓完详情顺带刷新商品块与向量。

    limit 由调用方决定：自动同步沿用 details.MAX_PER_RUN 防止一次打太多请求，
    手动「强制重抓全部」按实际在售数量放开，否则按钮名不副实（只能抓前 120 张）。
    """
    from . import details
    kw = {"changed_ids": changed_ids, "backfill": backfill}
    if limit:
        kw["limit"] = limit
    res = {"details": details.refresh(**kw)}
    res["index"] = rebuild_products()
    from . import embed
    if embed.enabled():
        try:
            res["embed"] = embed.run()
        except Exception as e:
            res["embed"] = {"error": str(e)[:300]}
    return res
