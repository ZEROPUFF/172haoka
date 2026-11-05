"""给 eval_set.json 标注 gold_chunk_id，产出 eval_set_labeled.json。

标注依据是人工逐条核对 kb_chunks 正文后的判断，映射表硬编码在 LABELS 里，
每一行都带 note 说明「为什么是这一块」，便于复查与后续重跑。

**定位方式：按 heading 文本，不按 seq。**
原因：分块逻辑改过之后，未重建的文档 seq 会整体漂移；一旦某篇被 rebuild，
基于 seq 的标注就全部错位。heading 是语义稳定的，分块版本变了也能命中。

用法：
    python dev_tools/label_eval_set.py
"""
import json
import sqlite3
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "haoka.db"
SRC = ROOT / "eval_set.json"
OUT = ROOT / "eval_set_labeled.json"

# q -> (定位方式, 值, confidence, note)
#   ("kb", (doc_id, heading片段))  知识库块：按 heading 包含匹配，多条取 seq 最小
#   ("cid", "product:4779")        商品块：直接给 chunk_id
LABELS = {
    "首充要充多少": ("kb", ("md-客户常见问题", "首充要充多少"), "high",
        "标题即「首充要充多少？必须首充吗？」，正文给了常见金额(100/200元)、必须一次性充够、走指定渠道。"),

    "照片怎么拍才能过审": ("kb", ("md-客户常见问题", "照片怎么拍才算合格"), "medium",
        "标题「照片怎么拍才算合格？身份证照片有什么要求？」与问法直接对应，正文含2cm留白/横屏/无反光/禁电子证件照。另有「激活要传什么照片」块讲激活场景，为并列候选。"),

    "收货地址怎么填才不会被拦": ("kb", ("md-客户常见问题", "收货地址怎么填"), "high",
        "标题「收货地址怎么填？为什么我的地址被拦了？」正中问题，正文解释省市区重复填写导致审核失败。"),

    "多久能发货": ("kb", ("md-客户常见问题", "多久能发货"), "high",
        "标题「多久能发货？订单什么时候能到？审核要多久？」完全对应，正文给出1小时到半个月的区间及原因。"),

    "怎么查物流": ("kb", ("md-客户常见问题", "怎么查物流"), "high",
        "标题「怎么查物流？快递到哪了？」完全对应，正文说明用收货手机号登录顺丰/中通/圆通小程序。"),

    "卡到了怎么激活": ("kb", ("md-客户常见问题", "卡到了怎么激活"), "high",
        "标题「卡到了怎么激活？」完全对应，正文区分快递激活/上门激活/自主激活三种方式。"),

    "合约期多久": ("kb", ("md-客户常见问题", "合约期多久"), "high",
        "标题含「合约期多久？这个卡有合约期吗？」并覆盖违约金，正文给出常见半年/12个月及注销影响。"),

    "一证五户是什么意思": ("kb", ("md-客户常见问题", "一证五户"), "high",
        "标题「一个人能办几张？一证五户、一证十户是什么？」直接解释了该名词。"),

    "能不能办副卡": ("kb", ("md-客户常见问题", "能办副卡吗"), "high",
        "标题「能办副卡吗？」，正文说明部分套餐支持并举例(广电飞倾卡两张、每张10元/月)。"),

    "为什么刚激活没有5G信号": ("kb", ("md-客户常见问题", "为什么手机不显示 5G"), "high",
        "标题含「为什么手机不显示 5G？」，正文明确刚激活有一小段延迟、与卡本身无关。另有 shared 块「顾客对于套餐的疑问 / 5g」首句直接命中，但后半段跑题到首月折算。"),

    "卡怎么注销": ("kb", ("md-客户常见问题", "卡怎么注销"), "high",
        "标题「卡怎么注销？不想用了怎么办？」直接对应，正文按运营商给了App/营业厅路径。"),

    "29元以内200G以上的广电卡": ("cid", "product:4779", "medium",
        "广电飞甜卡【29元230G】：operator=广电、monthly_fee=29、data_gb=230，同时满足两个数值条件且流量与佣金(145)在同类中最高。3941/4633 同样满足，为并列正确答案。"),

    "39元200G的联通卡": ("cid", "product:4922", "medium",
        "联通飞豹卡【39元200G+300分钟】2.0：operator=联通、monthly_fee=39、data_gb=200，与查询字面精确吻合。4904(同款1.0)、4292(39元240G) 同样满足条件，为并列正确答案。"),

    "山东济南的宽带": ("cid", "product:4458", "medium",
        "山东济南移动融合宽带：category=宽带、area=济南市，地区精确到市；product_name 同时含「山东济南」。4898-4903 同属济南宽带但 area 只到「山东」，精度较低。"),

    "联通先激活后发货怎么查单": ("kb", ("iyzullgy987caz4h", "第一种方法"), "high",
        "标题「第一种方法（推荐）」，正文给出订单查询入口、所需信息(收货手机号+身份证后四位)与四种状态的解读。「第二种方法」为备选路径。"),

    "佣金怎么结算": ("kb", ("coohvq9ghmi5pxq1", "正常的佣金流程"), "high",
        "标题「正常的佣金流程」，正文讲清 预计佣金→拉数据达标→解冻→提现 的完整链路与扣税。同文档另有一块同名 heading(尾段)，已按 seq 最小取主体块；rahwgip 系列讲秒反/次月反分类，属另一维度。"),

    "客户下单失败有哪些原因": ("kb", ("gscs7wgao8ldgw4o", "其他失败原因"), "medium",
        "该文档 1-5 类分块各讲一种原因，只有「其他失败原因」是清单式汇总(同身份/风险信息/年龄/地址解析/其他拦截)，最接近「有哪些原因」的诉求。理想答案应覆盖该文档多块，单 gold 只能取覆盖最广的一块。"),

    "黑名单怎么解除": ("kb", ("ag1fsykh6ggtiyqa", "最快的解除办法"), "high",
        "标题「最快的解除办法是」，正文给出联通App销户停机缴费的具体路径；同文档另两块分别是「怎么查询黑名单」与「工信部投诉教程」，均非解除。"),

    "套餐什么时候到账": ("kb", ("uol10c24kgpdkcxn", "套餐扣费与宣传不对"), "medium",
        "标题「套餐扣费与宣传不对」，正文讲月底返费的到账时间与查验方法。问句「到账」有歧义(流量包到账 vs 返费到账)，此处按返费取块。"),

    "广电飞花卡套外资费": ("kb", ("md-客户常见问题", "套外流量、通话怎么收费"), "high",
        "该块现含飞花卡 29 元 192G 这一档的套外价（流量5元/G、短信彩信0.1元/条、语音0.15元/分钟），并明确写了「只覆盖这一档、不能按运营商套用」，是该问的最直接答案。商品详情块 product:4742:detail 虽点名该卡，但全文无「套外」字段(全库20张广电卡均无此数据)，答不了价。"),

    "联通飞豹卡合约期": ("cid", "product:4922:detail", "medium",
        "该块正文明确「合约期：12个月」。注意 4904:detail(飞豹卡1.0) 同样写 12 个月且内容等价，评测时两者都应计为命中；商品信息块 product:4922 未含合约期字段。"),

    "流量是通用还是定向": ("kb", ("md-客户常见问题", "流量是通用还是定向"), "high",
        "标题「流量是通用还是定向？有没有免流？」完全对应，正文说明「定向范围」写无即全通用。"),

    "合约期内能注销吗": ("kb", ("md-客户常见问题", "合约期多久"), "high",
        "与「合约期多久」指向同一块：正文明确「合约期内注销可能产生违约金」、部分套餐写明无法注销，直接回答本问。"),

    "新疆西藏能发吗": ("kb", ("md-客户常见问题", "新疆西藏能发吗"), "high",
        "标题「哪些地区不能发货？新疆西藏能发吗？」完全对应，正文说明禁发地区逐套餐不同、需对商品页。"),

    "能不能异地使用": ("kb", ("md-客户常见问题", "出了省还能用吗"), "high",
        "标题「能不能异地使用？出了省还能用吗？」完全对应，正文说明流量通话全国通用、定向也是全国。"),

    "有靓号吗": ("kb", ("md-客户常见问题", "有靓号吗"), "high",
        "标题「能不能选号、选归属地？有靓号吗？」直接对应，正文说明号码由运营商分配、不能指定。"),

    "宽带怎么装": ("kb", ("md-客户常见问题", "宽带怎么装"), "high",
        "标题「有没有宽带套餐？宽带怎么装？怎么办宽带？」完全对应，正文说明下单后运营商联系上门安装。"),
}

ALLOWED = {"customer": {"customer", "shared"}, "agent": {"agent", "shared"}}


def resolve(conn, how, val, warns):
    if how == "cid":
        return conn.execute(
            "SELECT chunk_id, source, audience, heading FROM kb_chunks WHERE chunk_id=?",
            (val,)).fetchone()
    doc_id, frag = val
    rows = conn.execute(
        "SELECT chunk_id, source, audience, heading FROM kb_chunks "
        "WHERE source='kb' AND doc_id=? AND heading LIKE ? ORDER BY seq",
        (doc_id, "%" + frag + "%")).fetchall()
    if len(rows) > 1:
        warns.append("heading 片段「%s」匹配 %d 条，取 seq 最小：%s"
                     % (frag, len(rows), rows[0]["chunk_id"]))
    return rows[0] if rows else None


def main():
    items = json.loads(SRC.read_text(encoding="utf-8"))
    conn = sqlite3.connect(str(DB))
    conn.row_factory = sqlite3.Row

    out, warns = [], []
    for it in items:
        q = it["q"]
        if q not in LABELS:
            warns.append("未标注：%s" % q)
            out.append({**it, "gold_chunk_id": None,
                        "note": "无明确对应块", "confidence": "low"})
            continue
        how, val, conf, note = LABELS[q]
        row = resolve(conn, how, val, warns)
        if row is None:
            warns.append("定位失败：%s -> %s" % (q, val))
            out.append({**it, "gold_chunk_id": None,
                        "note": "无明确对应块", "confidence": "low"})
            continue
        if row["source"] == "kb" and row["audience"]:
            if row["audience"] not in ALLOWED[it["as"]]:
                warns.append("audience 不符：%s (用例 %s / 块 %s)"
                             % (q, it["as"], row["audience"]))
        out.append({**it, "gold_chunk_id": row["chunk_id"],
                    "note": note, "confidence": conf})

    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")

    dist = Counter(o["confidence"] for o in out)
    nulls = [o for o in out if o["gold_chunk_id"] is None]
    print("总数 %d ｜ high %d ｜ medium %d ｜ low %d ｜ gold=null %d"
          % (len(out), dist["high"], dist["medium"], dist["low"], len(nulls)))
    print("gold 去重后 %d 个" % len({o["gold_chunk_id"] for o in out}))

    seen = {}
    for o in out:
        seen.setdefault(o["gold_chunk_id"], []).append(o["q"])
    dup = {k: v for k, v in seen.items() if len(v) > 1}
    if dup:
        print("\n多条用例共用同一 gold：")
        for cid, qs in dup.items():
            print("  %-32s <- %s" % (cid, " / ".join(qs)))

    print("\ngold=null：%s" % ("、".join(o["q"] for o in nulls) if nulls else "0 条"))
    if warns:
        print("\n校验提示：")
        for w in warns:
            print("  " + w)
    print("\n写入", OUT)


if __name__ == "__main__":
    main()
