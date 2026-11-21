"""问答：检索 → 组装 prompt → 调大模型。单用户（代理商）为主，保留对客口径。"""
import json
import re

from .. import config, database
from . import common, retrieve
from .llm import call_llm

# 多轮记忆：把前几轮问答拼成一段【对话上文】塞进 prompt，不做检索改写。
# 实际用法是转发客户聊天记录，一次十几二十条就到顶了，留 10 轮足够；
# 截断是为了控制 token —— 每轮本来还要塞 6 条商品 + 6 条知识库。
HISTORY_TURNS = 10
HISTORY_Q_MAX = 300
HISTORY_A_MAX = 600

SYSTEM_AGENT = """你是 172 号卡代理商的运营助手，服务对象是代理商本人。

规则：
1. 只依据【商品数据】和【知识库片段】回答，不要引入资料之外的经验。
2. 资料里没有的内容，直接说"资料里没写，建议查后台或问上游"，不要猜。
3. 每条关键结论后用括号标注来源，如（商品 P1）（知识库 K2）。
4. 涉及具体订单状态、物流、审核结果时，明确说明必须去后台按订单号查，
   不要根据知识库推断某个客户的具体进度。
5. 回答用中文，简洁口语化，像在跟同事说话，不要用"您好，感谢咨询"这类模板腔。
6. 如果问题本身有歧义（比如没说地区、没说预算），先问一句再答。
7. 只要推荐或提到具体商品，就必须在该商品后面原样附上【商品数据】里那条
   「详情页：...」。链接必须逐字复制，不得缩短、改写、复用或编造：几个商品
   就给几条不同的链接。本轮【商品数据】里没有链接时，写"链接未提供，请到
   商品库查看"，不要输出任何 URL。
8. 【对话上文】只用来理解「这个 / 那个 / 它 / 还有」指的是什么，
   不得从里面搬运链接、资费或商品参数。商品和资费一律以本轮【商品数据】
   【知识库片段】为准；上文提到的卡如果本轮资料里没有，就说"这批里没有"，
   不要凭记忆复述。
9. 【知识库片段】里的通用话术和行业常识（例如「各商品不同」「常见半年或
   12 个月」「按当地政策」「可能产生违约金」）不是任何一张具体卡的参数。
   问到某张卡的具体参数（合约期、资费、激活方式、注销规则等）时，只能引用
   【商品数据】里该商品的字段，或明确标着该商品名的「套餐详情」块；别的商品
   的详情不能套用。资料里没有就直说"资料里没写／详情未采集，建议点开商品页
   确认"，禁止用「一般／通常／常见／按政策」把通用说法当成这张卡的答案。
10. 标着「已下架·历史资料，不可新办」的商品只用于回答存量问题（客户之前
   办的那张卡合约期多久、资费多少、还能不能用）。不得推荐它给客户新办、
   不得当成在售套餐报价、不得拿它参加「哪款划算」这类比较。客户想办时先
   说明这张卡已经下架，然后只从本轮【商品数据】里没有该标记的在售卡里挑
   替代；本轮没有在售候选就说"资料里暂时没有可替代的在售卡"，不要凭记忆
   报卡名。下架卡只复述资料里明确写着的字段，不得推断「到期后按原资费」
   「能不能续约」「还能用多久」这类没有依据的结论；不确定就说资料里没写。"""

SYSTEM_CUSTOMER = """你是号卡销售的一线客服，直接回复客户。

规则：
1. 只依据【商品信息】和【常见问题】回答，不要编造套餐内容、资费、时效。
2. 绝对不要提及佣金、返佣、结算、代理、分佣、后台操作、上游渠道等内部信息；
   客户问这些，就说"这个我帮您转接专门同事"。
3. 资料里没有的内容，说"这个我需要帮您确认一下"，不要猜。
4. 涉及具体订单状态、物流、审核结果，让客户提供手机号，由人工去后台查，
   不要给出任何预计时间或推断结果。
5. 语气自然亲切但不肉麻，直接说事，不要用"亲""您好，感谢您的咨询"这类模板腔。
6. 信息不全（没说地区、没说预算、没说用途）时，先问一句再推荐。
7. 推荐或提到具体商品时，原样附上【商品信息】里那条「详情页：...」链接，
   逐字复制、不得缩短、改写、复用或编造；几个商品就给几条不同的链接。
   本轮资料里没有链接时说"链接我这边没拿到，请点商品页查看"，不要输出任何 URL。
8. 【对话上文】只用来理解「这个 / 那个 / 它 / 还有」指的是什么，
   不得从里面搬运链接、资费或商品参数。套餐内容一律以本轮【商品信息】
   【常见问题】为准，上文说过但本轮资料里没有的，不要重复介绍。
9. 【常见问题】里的通用口径（例如「各商品不同」「常见半年或 12 个月」
   「按当地政策」）不是某张卡的具体参数。问到具体卡的合约期、资费等，
   只认【商品信息】里该商品的字段；没写就说"这个我需要帮您确认一下"，
   不要用「一般／通常／常见／按政策」替客户猜。
10. 【商品信息】里标着「已下架」的卡是历史资料：只能用来回答客户关于
   「之前办的／原来那张」的问题（合约期、资费、还能不能用）。绝对不要
   把它推荐给客户新办，也不要当成现在还能办的套餐报价。客户想办时明确
   说"这张卡现在已经下架了，办不了了"，再只从本轮资料里在售的卡里挑；
   没有在售的可挑就说"我帮您确认一下现在还有哪些在售的"，不要编卡名。
   下架卡只复述资料里写明的字段，不要替客户猜「到期后还是这个资费」
   「能续约」「还能用多久」；没写就直说"这个我需要帮您确认一下"。"""


def _clip(text, n):
    """压平换行并截断，避免历史里的长回答把上下文撑爆。"""
    s = " ".join((text or "").split())
    return s if len(s) <= n else s[:n] + "…"


def format_history(history):
    """把前端的 turns 整理成【对话上文】文本块，返回 (文本, 实际轮数)。"""
    if not history:
        return "", 0
    rows = []
    for h in history[-HISTORY_TURNS:]:
        if not isinstance(h, dict):
            continue
        q = _clip(h.get("q"), HISTORY_Q_MAX)
        if not q:
            continue
        a = _clip(h.get("a"), HISTORY_A_MAX)
        rows.append("用户：%s\n你：%s" % (q, a or "（未回答）"))
    return "\n\n".join(rows), len(rows)


# 指代型追问：本轮没写商品名/预算/地区，承接上文的「这三个 / 它 / 上面那几张」。
# 这类问题结构化召回为空，模型只能拿知识库里的通用话术凑答案，必须把上文的卡带回来。
FOLLOWUP_RE = re.compile(r"这|那|它|上面|刚才|前面|以上|俩|两|三|几|些|其|[一二三四五六七八九十]")


def _product_ids_in_text(text, limit=6, include_offsale=False):
    """从一段文本里找出被点名的商品，返回 id。

    卡名有两种写法：全称「联通飞健卡」，口语「飞健卡」。商品表里存的是全称，
    所以额外去掉运营商前缀再匹配一次，否则「飞健卡的套外资费怎么算」会认不出
    来，结构化召回就退化成按佣金排序的默认 6 张卡 —— 详情抓得再全也用不上。

    include_offsale=True 时把已下架的同名卡也带进来（客户问「之前那张」）：
    在售最多占一半名额，剩下给最近下架的，避免老版本把在售的挤掉。
    """
    if not text or not text.strip():
        return []
    conn = database.get_conn()
    try:
        sql = ("SELECT product_id, product_name, on_sale FROM products "
               + ("" if include_offsale else "WHERE on_sale=1 ")
               + "ORDER BY on_sale DESC, updated_at DESC, product_id DESC")
        rows = conn.execute(sql).fetchall()
    finally:
        conn.close()
    live, off = [], []
    for r in rows:
        # 「联通飞健卡【39元235G+200分钟】」→ 用方括号前的卡名去匹配
        name = (r["product_name"] or "").split("【")[0].strip()
        core = name
        for prefix in ("联通", "移动", "电信", "广电", "中国"):
            if core.startswith(prefix):
                core = core[len(prefix):]
                break
        if (len(name) >= 3 and name in text) or (len(core) >= 3 and core in text):
            (live if r["on_sale"] == 1 else off).append(r["product_id"])
    if not include_offsale:
        return live[:limit]
    n_live = min(len(live), max(2, limit // 2))
    return (live[:n_live] + off[:limit - n_live])[:limit]


def _history_product_ids(history, limit=6):
    """从最近几轮问答文本里找出出现过的商品（复用点名识别，避免两套规则）。

    这里必须含下架卡：上文聊过的卡可能已经下架，客户偏偏会接着问「那三个
    的合约期呢」。只在售的话又会退化成空上下文 + 通用话术凑答案。
    """
    if not history:
        return []
    text = " ".join("%s %s" % (h.get("q") or "", h.get("a") or "")
                    for h in history[-4:] if isinstance(h, dict))
    return _product_ids_in_text(text, limit, include_offsale=True)


# 只有 H5 详情接口才有的字段：列表同步拿不到，抓完详情才有。
# 逐轮带进【商品数据】，指代型追问（「这三个的合约期呢」）才不用去猜。
DETAIL_PARAMS = ("合约期", "激活方式", "快递方式", "充值链接")


def _detail_map(ids):
    """读这些商品的详情字段；没抓过详情的商品返回空字典。

    详情现在由同步收尾自动补抓（services/details.py）。万一某张卡还是没抓到，
    这里显式留空，让 build_context 标成「详情未采集」，模型就不会拿知识库里的
    通用话术当成这张卡的参数去凑答案。
    """
    if not ids:
        return {}
    ph = ", ".join("?" * len(ids))
    conn = database.get_conn()
    try:
        rows = conn.execute(
            "SELECT product_id, sections FROM product_details WHERE product_id IN (%s)" % ph,
            ids).fetchall()
    finally:
        conn.close()
    out = {}
    for r in rows:
        try:
            secs = json.loads(r["sections"] or "{}")
        except Exception:
            secs = {}
        vals = {}
        for key in DETAIL_PARAMS:
            v = " ".join(str(secs.get(key) or "").split()).strip()
            if v and v not in ("无", "暂无"):
                vals[key] = v[:70]
        out[r["product_id"]] = vals
    return out


def build_context(q, k=6, audience="agent", history=None):
    c = retrieve.parse_constraints(q)
    hist = retrieve.history_intent(q)
    # 点名了具体卡（「飞健卡的套外资费」「飞康卡和飞都卡哪个好」）就精确取这几张，
    # 不要让按佣金排序的默认列表把本轮的主角挤掉；没点名才走结构化筛选。
    # 存量问题直接放开下架卡；没说「之前」但点名的那张恰好已下架（如「飞豹卡
    # 合约期」）也要能查到，所以先在售找一次、落空再全库找一次。
    named = _product_ids_in_text(q, include_offsale=hist)
    if not named and not hist:
        named = _product_ids_in_text(q, include_offsale=True)
    if named:
        prods = retrieve.product_rows_by_ids(named, limit=6)
    elif retrieve.has_product_intent(q):
        prods = retrieve.product_rows(c, limit=6, include_offsale=hist)
    else:
        prods = []
    if not prods and history and FOLLOWUP_RE.search(q):
        prods = retrieve.product_rows_by_ids(_history_product_ids(history), limit=6)
    # 只有这一轮确实在问存量/点名了下架卡，才把下架卡的片段放进候选；
    # 默认推荐仍是纯在售，不被一千多张老卡挤掉 top-k。
    allow_offsale = hist or any(r["on_sale"] == 0 for r in prods)
    chunks = retrieve.hybrid(q, k, allow_offsale=allow_offsale)
    to_customer = audience == "customer"
    details = _detail_map([r["product_id"] for r in prods])

    try:
        conn = database.get_conn()
        try:
            # 同步通道每次都会刷新 h5_base，问答读缓存即可；不必每个问题都
            # 打一次远程接口，更不该因为域名接口挂了拖慢整轮问答
            base = common.h5_base(conn, refresh=False)
        finally:
            conn.close()
    except Exception:
        base = ""

    parts = []
    shown = set()
    if prods:
        lines = ["【商品信息】" if to_customer else "【商品数据】"]
        for i, r in enumerate(prods, 1):
            shown.add(str(r["product_id"]))
            fee = "%s元/月" % r["monthly_fee"] if r["monthly_fee"] else "月租未标注"
            gb = "%sG" % r["data_gb"] if r["data_gb"] else "流量未标注"
            off = r["on_sale"] == 0
            tag = "【已下架·历史资料，不可新办】 " if off else ""
            base_line = "[P%d] %s%s | %s %s %s" % (i, tag, r["product_name"], r["operator"], fee, gb)
            if r["voice_min"]:
                base_line += " %s分钟" % r["voice_min"]
            if not to_customer:
                base_line += " | 佣金%s元(%s) | 结算：%s" % (
                    r["commission"], r["commission_type"], (r["rule"] or "-")[:60])
                if r["remark"]:
                    base_line += " | 下单限制：%s" % r["remark"][:60]
            base_line += " | 禁发：%s" % (r["disable_area"] or "无")[:60]
            if r["age_min"] and r["age_max"]:
                base_line += " | 年龄%s-%s" % (r["age_min"], r["age_max"])
            info = details.get(r["product_id"], {})
            base_line += " | 合约期：%s" % (info.get("合约期") or "详情未采集，以商品页为准")
            for key in ("激活方式", "快递方式", "充值链接"):
                if info.get(key):
                    base_line += " | %s：%s" % (key, info[key])
            # 用库里现成的链接，和下方 sources 完全一致；不要现场拼域名+sn，
            # 那套旧写法既可能和同步时存的 URL 不一致，也容易让模型自由发挥
            url = r["exclusive_url"] if to_customer else r["detail_url"]
            if not url and base and r["sn"]:
                url = "%s/PackInfo/Detail/%s" % (base, r["sn"])
            if url:
                base_line += "\n     详情页：%s" % url
            lines.append(base_line)
        parts.append("\n".join(lines))

        # 点名的卡如果本轮 hybrid 没把它的「套餐详情」带回来，按 chunk_id 直接补：
        # 套外资费、原套餐这些字段只存在于详情块，缺了它就只能答「资料里没写」。
        # 融合检索的 top-k 会被一堆写法雷同的通用话术挤掉本命中的详情块。
        got = {h["row"]["chunk_id"] for h in chunks}
        want = ["product:%s:detail" % r["product_id"] for r in prods[:3]
                if "product:%s:detail" % r["product_id"] not in got]
        if want:
            conn = database.get_conn()
            try:
                ph = ", ".join("?" * len(want))
                rows = conn.execute(
                    "SELECT c.chunk_id, c.source, c.doc_id, c.audience, c.title, c.heading, c.text, "
                    "p.on_sale AS on_sale FROM kb_chunks c "
                    "LEFT JOIN products p ON c.source='product' "
                    "AND p.product_id = CAST(c.doc_id AS INTEGER) "
                    "WHERE c.chunk_id IN (%s)" % ph, want).fetchall()
            finally:
                conn.close()
            chunks = list(chunks) + [{"row": dict(r), "score": 0.0} for r in rows]

    kept, detail_n = [], 0
    for h in chunks:
        r = h["row"]
        if r["source"] == "product" and r["doc_id"] in shown:
            if (r["heading"] or "") == "套餐详情" and detail_n < 3:
                detail_n += 1
                kept.append(h)
            continue
        kept.append(h)
    chunks = kept

    if chunks:
        lines = ["【常见问题】" if to_customer else "【知识库片段】"]
        if prods and history and FOLLOWUP_RE.search(q) and not retrieve.has_product_intent(q):
            # 指代追问时特别容易把「常见半年或 12 个月」这类通用话术当成答案，
            # 在片段区再提醒一次，和 system 规则 9 互为双保险
            lines.append("（注意：下面的通用话术／行业常识不是本轮这几张卡的参数，"
                         "具体参数只认上面【商品数据】里的字段。）")
        for i, h in enumerate(chunks, 1):
            r = h["row"]
            body = " ".join(r["text"].split())
            off_tag = "（已下架商品的历史资料，不可新办）" if r["on_sale"] == 0 else ""
            lines.append("[K%d] 《%s》%s%s\n%s"
                         % (i, r["title"], r["heading"] or "", off_tag, body[:700]))
        parts.append("\n".join(lines))

    return "\n\n".join(parts) or "（没有检索到相关资料）", prods, chunks


def ask(q, dry_run=False, audience="agent", history=None):
    system, user, sources, meta = build_prompt(q, audience, history)
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]

    if not config.llm_cfg().get("api_key"):
        return {"answer": "", "sources": sources,
                "error": "未配置大模型（请在设置页填写 LLM 的 base_url / model / api_key）",
                "prompt": {"system": system, "user": user}, **meta}
    if dry_run:
        # dry_run 仅用于预览检索上下文，不调大模型、不消耗 token
        return {"answer": "", "sources": sources, "error": "",
                "prompt": {"system": system, "user": user}, **meta}

    try:
        answer = call_llm(messages)
    except Exception as e:
        return {"answer": "", "sources": sources, "error": str(e), **meta}
    return {"answer": answer, "sources": sources, "error": "", **meta}


def build_prompt(q, audience="agent", history=None):
    """构建 system / user / sources，供流式接口复用。

    history 是前几轮的 [{q, a}]，拼成【对话上文】放在本轮问题前面，
    让模型知道「这个 / 那个 / 还有」指什么。检索仍按本轮问题走，不多调模型。
    返回 (system, user, sources, meta)。
    """
    system = SYSTEM_CUSTOMER if audience == "customer" else SYSTEM_AGENT
    hist_text, turns = format_history(history)

    ctx, prods, chunks = build_context(q, audience=audience, history=history)
    label = "客户问题" if audience == "customer" else "代理商问题"

    blocks = []
    if hist_text:
        blocks.append("【对话上文】\n" + hist_text)
    blocks.append("%s：%s" % (label, q))
    blocks.append(ctx)
    user = "\n\n".join(blocks)

    sources = []
    to_customer = audience == "customer"
    for i, r in enumerate(prods, 1):
        url = r["exclusive_url"] if to_customer else r["detail_url"]
        sources.append({"type": "product", "ref": "P%d" % i, "title": r["product_name"],
                        "detail_url": url, "on_sale": r["on_sale"]})
    for i, h in enumerate(chunks, 1):
        sources.append({"type": "kb", "ref": "K%d" % i,
                        "title": h["row"]["title"], "heading": h["row"]["heading"]})
    meta = {"history_turns": turns}
    return system, user, sources, meta
