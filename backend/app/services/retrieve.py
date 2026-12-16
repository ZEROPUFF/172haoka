"""混合检索：结构化过滤（SQL） + 中文二元组 TF-IDF 文本召回 + 向量召回。

为什么不用 FTS5 做主力：trigram 要求 token ≥3 字，而「佣金」「激活」「广电」这些
2 字词必然 0 命中。改用二元组 TF-IDF 全表扫描，205 块一次 <10ms 足够。
kb_fts 表保留，语料涨到几万块再切 BM25。

单用户（代理商）场景：不再按受众隔离，全部可见。

默认召回只放 on_sale=1 的商品块：推荐/选卡这类问题不能被一千多张办不了的
老卡挤占 top-k。但客户会问「之前办的那张卡」，所以索引里保留全部商品块，
检索提供 allow_offsale 开关 —— 命中历史语义或点名下架卡时才放开，放开的
这一轮里下架块轻微降权，并在返回行里带 on_sale 供上层标注「已下架」。
products 表里已不存在的孤儿商品块（p.product_id 为 NULL）两种模式都排除。
"""
import math
import re
from .. import database
from . import embed

OPERATORS = ("移动", "联通", "电信", "广电")
PROVINCES = ("北京", "天津", "河北", "山西", "内蒙古", "辽宁", "吉林", "黑龙江", "上海",
             "江苏", "浙江", "安徽", "福建", "江西", "山东", "河南", "湖北", "湖南",
             "广东", "广西", "海南", "重庆", "四川", "贵州", "云南", "西藏", "陕西",
             "甘肃", "青海", "宁夏", "新疆")
CITIES = ("济南", "青岛", "苏州", "无锡", "常州", "东营", "沈阳", "西安", "成都",
          "武汉", "南京", "昆明", "南宁", "合肥", "石家庄", "郑州", "长沙", "杭州",
          "广州", "深圳", "重庆", "南昌", "太原", "哈尔滨", "长春", "大连", "福州",
          "厦门", "贵阳", "兰州", "乌鲁木齐", "呼和浩特", "海口", "银川", "西宁")

# 城市 → 省份（判断禁发时省份也要一起排除）
CITY_PROVINCE = {
    "济南": "山东", "青岛": "山东", "东营": "山东", "苏州": "江苏", "无锡": "江苏",
    "常州": "江苏", "南京": "江苏", "沈阳": "辽宁", "大连": "辽宁", "西安": "陕西",
    "成都": "四川", "武汉": "湖北", "昆明": "云南", "南宁": "广西", "合肥": "安徽",
    "石家庄": "河北", "郑州": "河南", "长沙": "湖南", "杭州": "浙江", "广州": "广东",
    "深圳": "广东", "南昌": "江西", "太原": "山西", "哈尔滨": "黑龙江", "长春": "吉林",
    "福州": "福建", "厦门": "福建", "贵阳": "贵州", "兰州": "甘肃", "乌鲁木齐": "新疆",
    "呼和浩特": "内蒙古", "海口": "海南", "银川": "宁夏", "西宁": "青海",
}


def parse_constraints(q):
    """从自然语言里抽硬约束。宁可漏抽，不要错抽。"""
    c = {}
    for op in OPERATORS:
        if op in q:
            c["operator"] = op
            break
    m = re.search(r"(\d+)\s*(?:元|块)(?:以内|以下|之内|内)?", q)
    if m:
        c["max_fee"] = int(m.group(1))
    m = re.search(r"(\d+)\s*(?:G|GB)\s*(?:以上|起|\+)?", q)
    if m:
        c["min_data"] = int(m.group(1))
    # 「大流量」但没给具体数字 → 设温和下限（80G 这类能通过，排除 5G 小卡）
    if "min_data" not in c and re.search(r"大流量|流量多|流量大", q):
        c["min_data"] = 50
    # 「越低越好 / 便宜 / 最省」→ 按月租升序
    if re.search(r"越低越好|越便宜越好|便宜|最低|最省|省钱|实惠|划算", q):
        c["sort"] = "fee_asc"
    # 「最低价 / 最便宜 / 最低多少钱」是明确的比价诉求：客户要的是最低那档
    # 多少钱、哪张卡，不是一张按价格排好的推荐清单。上层据此排除加装包、
    # 强制价格升序，并约束模型的输出形式。
    if re.search(r"最低价|最低多少钱|最低多少|最便宜|价格最低|哪个最便宜|"
                 r"哪家最便宜|最低的|最划算的", q):
        c["price_focus"] = True
        c["sort"] = "fee_asc"
    if "宽带" in q:
        c["category"] = "宽带"
    elif re.search(r"[卡号]|手机|流量", q):
        c["category"] = "手机卡"
    for city in CITIES:
        if city in q:
            c["region"] = city
            break
    else:
        for prov in PROVINCES:
            if prov in q:
                c["region"] = prov
                break
    return c


def product_rows(c, limit=10, include_offsale=False):
    """结构化筛选商品。默认只在售；include_offsale 用于「之前那张卡」这类
    存量问题：在售结果照常给，再补几条相同约束下的下架卡（最近下架优先），
    由上层标注「已下架·不可新办」。下架卡永远不挤占在售结果的名额。
    """
    category = c.get("category") or "手机卡"
    is_bb = category == "宽带"
    where, args = ["p.category = ?"], [category]
    if c.get("operator"):
        where.append("p.operator = ?")
        args.append(c["operator"])
    # 宽带没有结构化的月租 / 流量字段（资费都写在商品名里，如「79元/月」「600元/年」），
    # 套用 max_fee / min_data 数值过滤会把结果直接筛成 0 条，故对宽带跳过。
    if not is_bb:
        if c.get("max_fee"):
            where.append("p.monthly_fee <= ?")
            args.append(c["max_fee"])
        if c.get("min_data"):
            where.append("p.data_gb >= ?")
            args.append(c["min_data"])
        # 比价时排除存量加装业务：5 元「流量加包」、会员年卡、新入网套餐都
        # 挂在 category='手机卡' 下，按月租升序会霸占前排，被误报成「最便宜
        # 的卡」。名字特征明确，只在 price_focus 时生效，其它推荐问题照常可见。
        if c.get("price_focus"):
            where.append("(p.product_name NOT LIKE '%加包%' "
                         "AND p.product_name NOT LIKE '%年卡%' "
                         "AND p.product_name NOT LIKE '%新入网%')")
    if c.get("region"):
        reg = c["region"]
        prov = CITY_PROVINCE.get(reg, reg)
        if is_bb:
            # 宽带的可办地区存在 area 字段（「江西」「成都」「山东-东营」），不是禁发地区
            where.append("(p.area LIKE ? OR p.area LIKE ?)")
            args += ["%" + reg + "%", "%" + prov + "%"]
        else:
            # 「在杭州」= 能在杭州办 → 排除禁发地区含杭州/浙江的卡（不是去找名字带杭州的卡）
            where.append("(p.disable_area IS NULL OR p.disable_area = '' OR "
                         "(p.disable_area NOT LIKE ? AND p.disable_area NOT LIKE ?))")
            args += ["%" + reg + "%", "%" + prov + "%"]
    base_where = " AND ".join(where)
    if is_bb:
        # 先用地区精确匹配度排序，再按佣金：area 越短（越接近省市）越相关
        order = "ORDER BY LENGTH(p.area), p.commission DESC"
    elif c.get("sort") == "fee_asc":
        order = "ORDER BY (p.monthly_fee IS NULL), p.monthly_fee ASC, p.data_gb DESC"
    elif c.get("min_data"):
        order = "ORDER BY p.data_gb DESC, (p.monthly_fee IS NULL), p.monthly_fee ASC"
    else:
        order = "ORDER BY p.commission DESC, p.data_gb DESC"
    conn = database.get_conn()
    try:
        live = conn.execute(
            "SELECT p.* FROM products p WHERE %s AND p.on_sale=1 %s LIMIT ?"
            % (base_where, order), args + [limit]).fetchall()
        if not include_offsale:
            return live
        # 下架卡单独按「最近更新」取，别和在售抢排序；最多 3 条，够回答
        # 「是不是那张已经下架的」，也不会把上下文撑爆。
        off = conn.execute(
            "SELECT p.* FROM products p WHERE %s AND p.on_sale=0 "
            "ORDER BY p.updated_at DESC, p.product_id DESC LIMIT ?"
            % base_where, args + [min(3, max(1, limit - len(live)))]).fetchall()
        return list(live) + list(off)
    finally:
        conn.close()


def product_rows_by_ids(ids, limit=10, only_on_sale=False):
    """按指定商品 id 精确取商品行，顺序与传入 ids 一致。

    点名某张卡、以及多轮追问（「这三个的合约期呢」）都走这里：本轮问题里
    没有运营商/预算/地区，结构化过滤召回不到任何东西，得把上文那几张卡带
    回来。默认不筛 on_sale —— 上文聊过的卡可能刚下架，客户偏偏会接着问它；
    需要只取在售时传 only_on_sale=True，状态由 ask 层标注。
    """
    if not ids:
        return []
    ids = [int(x) for x in ids][:limit]
    ph = ", ".join("?" * len(ids))
    live = " AND p.on_sale=1" if only_on_sale else ""
    conn = database.get_conn()
    try:
        rows = conn.execute(
            "SELECT p.* FROM products p WHERE p.product_id IN (%s)%s" % (ph, live),
            ids).fetchall()
    finally:
        conn.close()
    by_id = {r["product_id"]: r for r in rows}
    return [by_id[i] for i in ids if i in by_id]


PRODUCT_HINTS = ("推荐", "办卡", "选卡", "哪款", "哪张", "哪个好", "有什么好",
                 "多少钱", "月租", "便宜", "资费", "划算",
                 "宽带", "带宽", "装宽", "兆")


def has_product_intent(q):
    c = parse_constraints(q)
    if any(k in c for k in ("operator", "max_fee", "min_data", "region",
                            "price_focus")):
        return True
    return any(h in q for h in PRODUCT_HINTS)


# 存量/历史问题：客户在问「之前办的那张卡」，不是要挑新卡。命中后才放开
# 下架卡召回。刻意收得窄 —— 「还能办」「还能用」这类也是回头问老卡，
# 但「推荐」「便宜」等不在此列，默认推荐永远只看在售。
HISTORY_HINTS = ("之前", "以前", "原来", "原先", "当初", "当时", "老卡", "旧卡",
                 "存量", "已下架", "下架了", "还能办", "还能用", "还能续",
                 "之前办", "原来那", "以前那", "那张卡还")


def history_intent(q):
    return any(h in q for h in HISTORY_HINTS)


STOP = {"怎么", "什么", "可以", "能不", "不能", "一下", "的话", "我们", "你们",
        "请问", "多少", "哪些", "这个", "那个", "有没", "没有", "是不", "不是",
        "如何", "怎样", "需要", "如果", "但是", "因为", "所以", "然后",
        "为什", "么我", "我的", "还没", "单还", "么时", "为么"}


def bigrams(s):
    s = s.lower()
    grams = set()
    for seg in re.findall(r"[\u4e00-\u9fa5]+|[a-z0-9]+", s):
        if re.match(r"[a-z0-9]", seg):
            grams.add(seg)
        else:
            for i in range(len(seg) - 1):
                grams.add(seg[i:i + 2])
    return grams


# 商品块的有效性由 products.on_sale 决定；kb 块（c.source='kb'）不受影响。
# CAST 只对 source='product' 的行生效（AND 短路），doc_id 存的就是 product_id。
_LIVE_JOIN = (" LEFT JOIN products p ON c.source='product' "
              "AND p.product_id = CAST(c.doc_id AS INTEGER) ")
# 默认：只召回在售商品块；放开：允许下架卡，但仍排除 products 里已不存在的孤儿块。
_LIVE_WHERE = " WHERE (c.source <> 'product' OR p.on_sale = 1) "
_ALLOW_WHERE = " WHERE (c.source <> 'product' OR p.product_id IS NOT NULL) "
# 历史问题这一轮里，下架块轻微降权：点名精确命中不会被压下去，但泛问时
# 在售卡仍优先，免得又回到「一千多张老卡挤掉 top-k」。
OFFSALE_WEIGHT = 0.8


def _audience_sql(audience):
    """顾客端只召回对客可见的知识库块：customer / shared。

    agent 块是给代理商看的内部话术（佣金、结算、后台操作、上游口径），
    顾客端请求 audience='customer'，绝不能把它们塞进【常见问题】和
    sources 里给客户看。代理端保持原样（全部召回）。
    """
    if not audience or audience == "agent":
        return ""
    return " AND IFNULL(c.audience,'agent') <> 'agent' "


def text_search(q, k=6, allow_offsale=False, audience="agent"):
    where = (_ALLOW_WHERE if allow_offsale else _LIVE_WHERE) + _audience_sql(audience)
    conn = database.get_conn()
    try:
        chunks = conn.execute(
            "SELECT c.chunk_id, c.source, c.doc_id, c.audience, c.title, c.heading, c.text, "
            "p.on_sale AS on_sale "
            "FROM kb_chunks c" + _LIVE_JOIN + where).fetchall()
    finally:
        conn.close()
    if not chunks:
        return []

    qg = bigrams(q) - STOP
    if not qg:
        return []

    docs = []
    for c in chunks:
        body = bigrams(c["text"])
        head = bigrams((c["title"] or "") + " " + (c["heading"] or ""))
        docs.append((c, body, head))

    n = len(docs)
    df = {g: sum(1 for _, b, h in docs if g in b or g in h) for g in qg}
    idf = {g: math.log((n + 1) / (df[g] + 0.5)) for g in qg}
    total = sum(idf.values()) or 1.0

    scored = []
    for c, body, head in docs:
        hit = [g for g in qg if g in body or g in head]
        if not hit:
            continue
        raw = sum(idf[g] for g in hit)
        head_hit = [g for g in qg if g in head]
        head_ratio = sum(idf[g] for g in head_hit) / total
        score = 0.55 * raw / total + 0.25 * len(hit) / len(qg) + 0.20 * head_ratio
        scored.append((score, len(hit), c))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    return [(s, c) for s, _, c in scored[:k]]


def vector_search(q, k=6, allow_offsale=False, audience="agent"):
    if not embed.enabled():
        return []
    where = (_ALLOW_WHERE if allow_offsale else _LIVE_WHERE) + _audience_sql(audience)
    conn = database.get_conn()
    try:
        rows = conn.execute(
            "SELECT e.chunk_id, e.vec, c.source, c.doc_id, c.audience, c.title, c.heading, c.text, "
            "p.on_sale AS on_sale "
            "FROM embeddings e JOIN kb_chunks c ON c.chunk_id = e.chunk_id"
            + _LIVE_JOIN + where).fetchall()
    finally:
        conn.close()
    if not rows:
        return []
    try:
        qv = embed.embed_texts([q])[0]
    except Exception as e:
        print("（向量检索跳过：%s）" % e)
        return []
    scored = []
    for r in rows:
        scored.append((embed.cosine(qv, embed.unpack(r["vec"])), r))
    scored.sort(key=lambda x: -x[0])
    return [(s, r) for s, r in scored[:k]]


def hybrid(q, k=6, allow_offsale=False, audience="agent"):
    merged = {}
    for i, (s, r) in enumerate(vector_search(q, k, allow_offsale=allow_offsale, audience=audience)):
        merged[r["chunk_id"]] = {"score": 0.55 * (s - i * 0.02), "row": r, "via": "vec"}
    for s, r in text_search(q, k, allow_offsale=allow_offsale, audience=audience):
        d = merged.get(r["chunk_id"])
        if d is None:
            merged[r["chunk_id"]] = {"score": 0.45 * s, "row": r, "via": "text"}
        else:
            d["score"] += 0.45 * s
            d["via"] += "+text"
    for d in merged.values():
        if d["row"]["on_sale"] == 0:
            d["score"] *= OFFSALE_WEIGHT
    out = sorted(merged.values(), key=lambda d: -d["score"])
    return out[:k]
