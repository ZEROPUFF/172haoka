"""给 eval_set.json 标注 gold_chunk_id，产出 eval_set_labeled.json。

标注依据是人工逐条核对 kb_chunks 正文后的判断，映射表硬编码在 LABELS 里，
每一行都带 note 说明「为什么是这一块」，便于复查与后续重跑。

用法：
    python dev_tools/label_eval_set.py
"""
import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "haoka.db"
SRC = ROOT / "eval_set.json"
OUT = ROOT / "eval_set_labeled.json"

# q -> (定位方式, 值, confidence, note)
#   ("kb", (doc_id, seq))  知识库块，按文档内序号定位
#   ("cid", "product:4779") 直接给 chunk_id（商品块用这种）
LABELS = {
    "首充要充多少": ("kb", ("md-客户常见问题", 17), "high",
        "标题即「首充要充多少？必须首充吗？」，正文给了常见金额(100/200元)、必须一次性充够、走指定渠道。"),

    "照片怎么拍才能过审": ("kb", ("md-客户常见问题", 2), "medium",
        "标题「照片怎么拍才算合格？身份证照片有什么要求？」与问法直接对应，正文含2cm留白/横屏/无反光/禁电子证件照。另有 :16 讲激活场景的照片要求，为并列候选。"),

    "收货地址怎么填才不会被拦": ("kb", ("md-客户常见问题", 3), "high",
        "标题「收货地址怎么填？为什么我的地址被拦了？」正中问题，正文解释省市区重复填写导致审核失败。"),

    "多久能发货": ("kb", ("md-客户常见问题", 9), "high",
        "标题「多久能发货？订单什么时候能到？审核要多久？」完全对应，正文给出1小时到半个月的区间及原因。"),

    "怎么查物流": ("kb", ("md-客户常见问题", 10), "high",
        "标题「怎么查物流？快递到哪了？」完全对应，正文说明用收货手机号登录顺丰/中通/圆通小程序。"),

    "卡到了怎么激活": ("kb", ("md-客户常见问题", 15), "high",
        "标题「卡到了怎么激活？」完全对应，正文区分快递激活/上门激活/自主激活三种方式。"),

    "合约期多久": ("kb", ("md-客户常见问题", 24), "high",
        "标题含「合约期多久？这个卡有合约期吗？」并覆盖违约金，正文给出常见半年/12个月及注销影响。"),

    "一证五户是什么意思": ("kb", ("md-客户常见问题", 7), "high",
        "标题「一个人能办几张？一证五户、一证十户是什么？」直接解释了该名词。"),

    "能不能办副卡": ("kb", ("md-客户常见问题", 33), "high",
        "标题「能办副卡吗？」，正文说明部分套餐支持并举例(广电飞倾卡两张、每张10元/月)。"),

    "为什么刚激活没有5G信号": ("kb", ("md-客户常见问题", 32), "high",
        "标题含「为什么手机不显示 5G？」，正文明确刚激活有一小段延迟、与卡本身无关。shared 块 uol10c2:0 首句也直接命中，但后半段跑题到首月折算。"),

    "卡怎么注销": ("kb", ("md-客户常见问题", 41), "high",
        "标题「卡怎么注销？不想用了怎么办？」直接对应，正文按运营商给了App/营业厅路径。"),

    "29元以内200G以上的广电卡": ("cid", "product:4779", "medium",
        "广电飞甜卡【29元230G】：operator=广电、monthly_fee=29、data_gb=230，同时满足两个数值条件且流量与佣金(145)在同类中最高。3941/4633 同样满足，为并列正确答案。"),

    "39元200G的联通卡": ("cid", "product:4922", "medium",
        "联通飞豹卡【39元200G+300分钟】2.0：operator=联通、monthly_fee=39、data_gb=200，与查询字面精确吻合。4904(同款1.0)、4292(39元240G) 同样满足条件，为并列正确答案。"),

    "山东济南的宽带": ("cid", "product:4458", "medium",
        "山东济南移动融合宽带：category=宽带、area=济南市，地区精确到市；product_name 同时含「山东济南」。4898-4903 同属济南宽带但 area 只到「山东」，精度较低。"),

    "联通先激活后发货怎么查单": ("kb", ("iyzullgy987caz4h", 4), "high",
        "标题「第一种方法（推荐）」，正文给出订单查询入口、所需信息(收货手机号+身份证后四位)与四种状态的解读。:5 是第二种方法，为备选路径。"),

    "佣金怎么结算": ("kb", ("coohvq9ghmi5pxq1", 0), "high",
        "标题「正常的佣金流程」，正文讲清 预计佣金→拉数据达标→解冻→提现 的完整链路与扣税。rahwgip 系列讲秒反/次月反的分类，属另一维度。"),

    "客户下单失败有哪些原因": ("kb", ("gscs7wgao8ldgw4o", 5), "medium",
        "该文档 1-5 类分块各讲一种原因，只有 :5「其他失败原因」是清单式汇总(同身份/风险信息/年龄/地址解析/其他拦截)，最接近「有哪些原因」的诉求。理想答案应覆盖 :0-:5，单 gold 只能取覆盖最广的一块。"),

    "黑名单怎么解除": ("kb", ("ag1fsykh6ggtiyqa", 1), "high",
        "标题「最快的解除办法是」，正文给出联通App销户停机缴费的具体路径；:0 是如何查询、:2 是工信部投诉，均非解除。"),

    "套餐什么时候到账": ("kb", ("uol10c24kgpdkcxn", 1), "medium",
        "标题「套餐扣费与宣传不对」，正文讲月底返费的到账时间与查验方法。问句「到账」有歧义(流量包到账 vs 返费到账)，此处按返费取块；若指流量包，应改标 md-客户常见问题:19(但该块 audience=customer，与 agent 视角不符)。"),

    "广电飞花卡套外资费": ("kb", ("md-客户常见问题", 25), "low",
        "有争议：product:4742:detail 与 product:4928:detail 均无「套外」字段(已全文检索确认)，商品块答不了这个价；:25「套外流量、通话怎么收费？」是唯一说明套外资费查法与示例的块。但若评测目标是「实体匹配」(问哪张卡就返回哪张卡的详情)，则应标 product:4742:detail。取向取决于评测目的，故记 low。"),

    "联通飞豹卡合约期": ("cid", "product:4922:detail", "medium",
        "该块正文明确「合约期：12个月」。注意 4904:detail(飞豹卡1.0) 同样写 12 个月且内容等价，评测时两者都应计为命中；商品信息块 product:4922 未含合约期字段。"),

    "流量是通用还是定向": ("kb", ("md-客户常见问题", 26), "high",
        "标题「流量是通用还是定向？有没有免流？」完全对应，正文说明「定向范围」写无即全通用。"),

    "合约期内能注销吗": ("kb", ("md-客户常见问题", 24), "high",
        "与「合约期多久」指向同一块：正文明确「合约期内注销可能产生违约金」、部分套餐写明无法注销，直接回答本问。"),

    "新疆西藏能发吗": ("kb", ("md-客户常见问题", 4), "high",
        "标题「哪些地区不能发货？新疆西藏能发吗？」完全对应，正文说明禁发地区逐套餐不同、需对商品页。"),

    "能不能异地使用": ("kb", ("md-客户常见问题", 31), "high",
        "标题「能不能异地使用？出了省还能用吗？」完全对应，正文说明流量通话全国通用、定向也是全国。"),

    "有靓号吗": ("kb", ("md-客户常见问题", 30), "high",
        "标题「能不能选号、选归属地？有靓号吗？」直接对应，正文说明号码由运营商分配、不能指定。"),

    "宽带怎么装": ("kb", ("md-客户常见问题", 38), "high",
        "标题「有没有宽带套餐？宽带怎么装？怎么办宽带？」完全对应，正文说明下单后运营商联系上门安装。"),
}

ALLOWED = {"customer": {"customer", "shared"}, "agent": {"agent", "shared"}}


def resolve(conn, how, val):
    if how == "cid":
        row = conn.execute(
            "SELECT chunk_id, source, audience, title FROM kb_chunks WHERE chunk_id=?",
            (val,)).fetchone()
        return row
    doc_id, seq = val
    return conn.execute(
        "SELECT chunk_id, source, audience, title FROM kb_chunks WHERE doc_id=? AND seq=?",
        (doc_id, seq)).fetchone()


def main():
    items = json.loads(SRC.read_text(encoding="utf-8"))
    conn = sqlite3.connect(str(DB))
    conn.row_factory = sqlite3.Row

    out, problems = [], []
    for it in items:
        q = it["q"]
        if q not in LABELS:
            problems.append("未标注：%s" % q)
            out.append({**it, "gold_chunk_id": None, "note": "无明确对应块",
                        "confidence": "low"})
            continue
        how, val, conf, note = LABELS[q]
        row = resolve(conn, how, val)
        if row is None:
            problems.append("定位失败：%s -> %s" % (q, val))
            out.append({**it, "gold_chunk_id": None, "note": "无明确对应块",
                        "confidence": "low"})
            continue
        # 校验 audience 与用例视角是否匹配（商品块无 audience，跳过）
        if row["source"] == "kb" and row["audience"]:
            if row["audience"] not in ALLOWED[it["as"]]:
                problems.append("audience 不符：%s (用例 %s / 块 %s)"
                                % (q, it["as"], row["audience"]))
        out.append({**it, "gold_chunk_id": row["chunk_id"],
                    "note": note, "confidence": conf})

    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")

    # ---- 汇总 ----
    total = len(out)
    dist = {"high": 0, "medium": 0, "low": 0}
    for o in out:
        dist[o["confidence"]] += 1
    nulls = [o for o in out if o["gold_chunk_id"] is None]
    uni_hi = len({o["gold_chunk_id"] for o in out if o["confidence"] == "high"})

    print("总数 %d ｜ high %d ｜ medium %d ｜ low %d ｜ gold=null %d"
          % (total, dist["high"], dist["medium"], dist["low"], len(nulls)))
    print("gold 去重后 %d 个（high 组去重 %d 个）" % (len({o["gold_chunk_id"] for o in out}), uni_hi))
    print()
    print("预期唯一 gold 被多条用例共用：")
    seen = {}
    for o in out:
        seen.setdefault(o["gold_chunk_id"], []).append(o["q"])
    for cid, qs in seen.items():
        if len(qs) > 1:
            print("  %-30s <- %s" % (cid, " / ".join(qs)))
    print()
    if nulls:
        print("gold=null：")
        for o in nulls:
            print("  %s" % o["q"])
    else:
        print("gold=null：0 条（全部 27 条都找到了可回答的块）")
    if problems:
        print()
        print("校验告警：")
        for p in problems:
            print("  " + p)
    print()
    print("已写入", OUT)


if __name__ == "__main__":
    main()
