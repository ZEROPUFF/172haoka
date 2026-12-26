"""商品详情抓取：合约期、激活方式、套外资费这些字段不在同步列表里。

`api/Products/Query` 返回的 raw_json 只有佣金/规则/禁发地区等基础字段，
`taocan` / `beizhu` 在新卡上常年为 null。真正的「套餐详情」在 H5 落地页的数据接口：

    GET https://h5api.lot-ml.com/api/PackInfo/Detail?id={sn}
    （无需登录态，返回 data 对象）

以前 product_details 里的 153 行是 2026-11-01 一次性导入的，此后同步进来的
新卡从来没有写过这张表，于是问答里只能显示「合约期：资料库未采集」，模型
还会拿知识库的通用话术去补。这里把抓取做成同步收尾的一部分。

sections 的键沿用 chunks.CUSTOMER_SECTIONS 与历史数据的中文字段名，
这样 chunks.detail_text() 不需要任何改动就能消费；额外补一个「产品套餐」
（接口的 packageDetail，里面往往含原套餐与套外资费），CUSTOMER_SECTIONS
里本来就有这一项，只是老数据没填过。
"""
import datetime as dt
import hashlib
import html as html_lib
import json
import re
import time
import urllib.parse
import urllib.request

from .. import config, database
from . import chunks, common

DETAIL_API = "https://h5api.lot-ml.com/api/PackInfo/Detail?id="

# 一次同步最多抓多少张：存量补缺 68 张左右，正常增量只有个位数。
# 设上限是为了防止某天目录全量换血时一口气打出去几百个请求。
MAX_PER_RUN = 120
DELAY = 0.15          # 相邻两次请求的最小间隔（秒）
TIMEOUT = 20
RETRIES = 2

# 接口字段 → sections 键。顺序只影响 raw_text 的可读性，
# detail_text() 输出顺序由 chunks.CUSTOMER_SECTIONS 决定。
FIELD_MAP = (
    ("产品套餐", "packageDetail"),
    ("优惠详情", "offerDetail"),
    ("合约期", "contractPeriod"),
    ("快递方式", "expressMeth"),
    ("激活方式", "actMeth"),
    ("充值链接", "rechargeLink"),
    ("办卡年龄", "ages"),
    ("不发货地区", "noCitys"),
    ("定向范围", "range"),
    ("复机及注销方式", "offMeth"),
    ("激活流程图", "actFlow"),
    ("温馨提示", "msg"),
)

# 详情里嵌了 base64 二维码/流程图，单条能到 40KB+，全删掉只留文字。
_IMG_RE = re.compile(r"<img\b[^>]*>", re.I)
_BLOCK_RE = re.compile(r"<\s*/?\s*(?:p|br|div|li|tr|h[1-6])\b[^>]*>", re.I)
_TAG_RE = re.compile(r"<[^>]*>")


def now():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def html_to_text(value):
    """接口字段是 HTML 片段；转成纯文本后复用 chunks.clean_text 的统一清洗。"""
    if value is None:
        return ""
    s = str(value)
    s = _IMG_RE.sub("", s)
    s = _BLOCK_RE.sub("\n", s)
    s = _TAG_RE.sub("", s)
    s = html_lib.unescape(s)
    return chunks.clean_text(s)


def to_sections(data):
    """把接口 data 转成 product_details.sections（中文键）；空字段不写。"""
    secs = {}
    for key, field in FIELD_MAP:
        v = html_to_text(data.get(field))
        if not v or v in ("无", "暂无"):
            continue
        secs[key] = v
    return secs


def raw_text_of(secs):
    return "\n".join("%s：%s" % (k, v) for k, v in secs.items())


def content_hash(secs):
    payload = json.dumps(secs, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def fetch_one(sn, retries=RETRIES):
    """抓一张卡的详情，返回 (sections, error)。失败返回 ({}, 错误文本)。"""
    if not sn:
        return {}, "缺少 sn"
    url = config.h5api_base() + "api/PackInfo/Detail?id=" + urllib.parse.quote(str(sn), safe="")
    last = None
    for _ in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": common.UA,
                "Accept": "application/json, text/plain, */*",
                "Origin": "https://web.haokalingqu.com",
                "Referer": "https://web.haokalingqu.com/",
            })
            with common.urlopen(req, timeout=TIMEOUT) as r:
                body = r.read().decode("utf-8", "replace")
            res = json.loads(body)
            if res.get("code") not in (0, None):
                return {}, "接口返回 code=%s %s" % (res.get("code"), res.get("message") or "")
            data = res.get("data")
            if not isinstance(data, dict) or not data:
                return {}, "接口没有返回详情（商品可能已下架）"
            return to_sections(data), None
        except Exception as e:
            last = e
            time.sleep(0.4)
    return {}, "%s: %s" % (type(last).__name__, last)


def save(conn, product_id, secs):
    """写 product_details；正文没变就不动 fetched_at，也不算「更新」。"""
    h = content_hash(secs)
    old = conn.execute("SELECT content_hash FROM product_details WHERE product_id=?",
                       (product_id,)).fetchone()
    if old and old["content_hash"] == h:
        return "unchanged"       # 与 refresh() 的统计键一致，别改回 "same"
    conn.execute(
        "INSERT INTO product_details(product_id, sections, raw_text, content_hash, fetched_at) "
        "VALUES (?,?,?,?,?) "
        "ON CONFLICT(product_id) DO UPDATE SET "
        "sections=excluded.sections, raw_text=excluded.raw_text, "
        "content_hash=excluded.content_hash, fetched_at=excluded.fetched_at",
        (product_id, json.dumps(secs, ensure_ascii=False), raw_text_of(secs), h, now()))
    return "updated" if old else "added"


def refresh(changed_ids=None, backfill=True, limit=MAX_PER_RUN, delay=DELAY, conn=None):
    """补抓详情。默认只处理「在售且没有详情」的卡；changed_ids 里的强制重抓。

    changed_ids 中已下架的卡也纳入：客户问「之前办的那张卡」时同样需要
    合约期/激活方式，而这次同步刚下架的卡往往正是马上会被问到的那批。
    只跟着「本次变更」走，不会每次同步都把 1500 多张老卡重抓一遍。

    单条失败只记录不中断，也不写空 sections 覆盖已有数据。同步收尾调用它，
    所以任何异常都不能让已经成功的同步变成前端报错。
    """
    own = conn is None
    conn = conn or database.get_conn()
    forced = {int(i) for i in (changed_ids or []) if i}
    try:
        if forced:
            ids = sorted(forced)[:MAX_PER_RUN]
            where = "(p.on_sale=1 OR p.product_id IN (%s))" % ", ".join("?" * len(ids))
            args = ids
        else:
            where, args = "p.on_sale=1", []
        rows = conn.execute(
            "SELECT p.product_id, p.sn, d.content_hash FROM products p "
            "LEFT JOIN product_details d ON d.product_id=p.product_id "
            "WHERE " + where + " AND p.sn IS NOT NULL AND p.sn<>'' "
            # 在售变更排前面：一次大批下架不该把刚同步进来的新卡挤到下次
            "ORDER BY p.on_sale DESC, p.product_id", args).fetchall()
        # 本次变更的卡排前面：万一某次目录大换血撞到上限，也不能把刚同步
        # 进来的新卡留到下一次才抓（同步完立刻问合约期就又是「未采集」）。
        forced_rows = [r for r in rows if r["product_id"] in forced]
        missing = [r for r in rows
                   if backfill and r["content_hash"] is None
                   and r["product_id"] not in forced]
        pending = forced_rows + missing
        targets = pending[:limit]
        out = {"total": len(rows), "targets": len(targets), "added": 0,
               "updated": 0, "unchanged": 0, "failed": 0,
               "deferred": len(pending) - len(targets),
               "skipped": len(rows) - len(pending), "errors": []}
        consec_net = 0
        for i, r in enumerate(targets):
            if i and delay:
                time.sleep(delay)
            if i and i % 20 == 0:
                print("[收尾] 详情 %d/%d（成功 %d，失败 %d）…" %
                      (i, len(targets), out["added"] + out["updated"] + out["unchanged"], out["failed"]),
                      flush=True)
            secs, err = fetch_one(r["sn"])
            if err:
                out["failed"] += 1
                if len(out["errors"]) < 10:
                    out["errors"].append({"product_id": r["product_id"], "error": err[:160]})
                # 网络层错误（超时/连不上）连续 5 张就直接中止，别干等几百次超时
                if err.split(":", 1)[0] in ("TimeoutError", "URLError", "OSError", "socket.timeout", "ConnectionError"):
                    consec_net += 1
                    if consec_net >= 5:
                        out["aborted"] = "连续 %d 张网络失败，已中止（上游不可达？）：%s" % (consec_net, err[:120])
                        print("[收尾] " + out["aborted"], flush=True)
                        break
                else:
                    consec_net = 0
                continue
            consec_net = 0
            if not secs:
                out["failed"] += 1
                if len(out["errors"]) < 10:
                    out["errors"].append({"product_id": r["product_id"],
                                         "error": "详情字段全为空"})
                continue
            try:
                state = save(conn, r["product_id"], secs)
                conn.commit()
                out[state] += 1
            except Exception as e:
                out["failed"] += 1
                if len(out["errors"]) < 10:
                    out["errors"].append({"product_id": r["product_id"],
                                         "error": "写库失败 " + str(e)[:140]})
        return out
    finally:
        if own:
            conn.close()
