"""流量卡性价比榜单：全国 Top10 + 按省份可发筛选的 Top10。

口径（和 retrieve 的地区判断保持一致，别另起一套）：
- 候选：在售手机卡、有月租、有流量。加装包/年卡/新入网不算办卡，排除。
- 排序：性价比 = data_gb / monthly_fee，降序；同性价比流量大的在前。
- 全国榜：全部候选都进，但每张带禁发地区，前端标注「部分地区禁发」。
- 省份榜：只留该省能办的 —— 禁发名单含该省（或省内城市）的排除；
  area 是具体省/市的专属卡，只有该专属地就是目标省才留；
  area=随机/收货地为归属地 的算全国卡，只要不禁发就留。
- 城市专属卡（area 是城市）用 CITY_PROVINCE 归到所属省份。
"""
from datetime import datetime, timezone

from .. import database
from .retrieve import PROVINCES, CITY_PROVINCE

# 加装/续费类，不是新办卡
_EXCLUDE = ("加包", "会员", "年卡", "新入网")

TOP_N = 10


def _can_buy_in(row, province):
    """这张卡在 target 省能不能办。row 是 products 的一行 dict。"""
    area = (row.get("area") or "").strip()
    # 专属卡：area 是具体省市，必须正好是该省才留
    if area and area not in ("随机", "收货地为归属地", "全国", "不限"):
        a_prov = CITY_PROVINCE.get(area, area)
        # area 可能带后缀（如「山东-东营」），取能匹配到的省
        matched = next((p for p in PROVINCES if area.startswith(p) or p == a_prov), a_prov)
        if matched != province:
            return False
    # 禁发名单：含该省（或该省的城市）就排除
    ban = row.get("disable_area") or ""
    if province in ban:
        return False
    for city, prov in CITY_PROVINCE.items():
        if prov == province and city in ban:
            return False
    return True


def _row_out(r):
    d = dict(r)
    fee = d.get("monthly_fee") or 0
    gb = d.get("data_gb") or 0
    ratio = round(gb / fee, 1) if fee else 0
    return {
        "product_id": d.get("product_id"),
        "name": d.get("product_name") or "",
        "operator": d.get("operator") or "",
        "monthly_fee": fee,
        "data_gb": gb,
        "voice_min": d.get("voice_min") or 0,
        "ratio": ratio,
        "area": d.get("area") or "",
        "disable_area": d.get("disable_area") or "",
        # 顾客端办理链接：带推广码的专属链接，没有时退回详情页
        "order_url": d.get("exclusive_url") or d.get("detail_url") or "",
        "detail_url": d.get("detail_url") or "",
        "on_sale": d.get("on_sale"),
    }


def _iso_utc(value):
    """库里存的是服务器本地时间（无时区），转成带时区的 ISO，让浏览器按访客时区显示。"""
    if not value:
        return ""
    try:
        dt = datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S").astimezone()
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        return ""


def _latest_update(conn):
    """数据最近一次成功更新的时间：最后一次成功同步的完成时间，没有日志时退回商品 last_seen。"""
    try:
        row = conn.execute(
            "SELECT finished_at FROM crawl_log "
            "WHERE status='ok' AND kind='手机卡' "
            "AND finished_at IS NOT NULL AND finished_at<>'' "
            "ORDER BY id DESC LIMIT 1").fetchone()
        if row and row["finished_at"]:
            return _iso_utc(row["finished_at"])
        row = conn.execute("SELECT MAX(last_seen) AS t FROM products").fetchone()
        return _iso_utc(row["t"] if row else "")
    except Exception:
        return ""


def get_rank(province=None, limit=TOP_N):
    """返回榜单。province=None 全国榜；否则该省可发榜。"""
    conn = database.get_conn()
    try:
        where = ["on_sale=1", "category='手机卡'",
                 "monthly_fee IS NOT NULL AND monthly_fee>0",
                 "data_gb IS NOT NULL AND data_gb>0"]
        args = []
        for kw in _EXCLUDE:
            where.append("product_name NOT LIKE ?")
            args.append("%" + kw + "%")
        rows = conn.execute(
            "SELECT product_id,product_name,operator,monthly_fee,data_gb,voice_min,"
            "area,disable_area,detail_url,exclusive_url,on_sale FROM products WHERE "
            + " AND ".join(where), args).fetchall()

        items = [_row_out(r) for r in rows]
        if province:
            province = province.strip().rstrip("省市自治区")
            # 「内蒙古自治区」→ 内蒙古
            for p in PROVINCES:
                if province.startswith(p):
                    province = p
                    break
            items = [it for it in items
                     if _can_buy_in({"area": it["area"], "disable_area": it["disable_area"]}, province)]

        # 性价比降序，同价比流量大的在前
        items.sort(key=lambda x: (-x["ratio"], -x["data_gb"], x["monthly_fee"]))
        return {"province": province or "全国", "total": len(items),
                "items": items[:limit], "updated_at": _latest_update(conn)}
    finally:
        conn.close()
