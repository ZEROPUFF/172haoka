"""顾客端上线前体检：把商品库、知识库、检索、榜单扫一遍。

用法（容器内 /app/backend 下）：
    python audit_customer.py

只读，不改任何数据。检查项：
  A. 商品：分类分布、在售非手机卡/靓号、在售手机卡名里的宽带词、缺月租/流量的卡
  B. 知识库：顾客可见块（customer/shared）里的宽带旧话术与内部敏感词
  C. 索引一致性：块 / FTS / 向量是否对齐、有没有待补向量
  D. 检索自测：顾客端问宽带、问佣金，实际会召回哪些块
  E. 榜单自测：全国榜返回条数与前几名
"""
import re
import sqlite3
import sys

from app import database
from app.services import rank, retrieve

BB_KW = ("宽带", "单宽", "FTTR", "包年", "宽融", "融合宽带")
SECRET_KW = ("佣金", "返佣", "分佣", "结算", "后台", "上游", "成本", "利润", "172号卡")


def sec(t):
    print("\n" + "=" * 8 + " " + t + " " + "=" * 8, flush=True)


def show(title, rows, limit=12):
    print("  [%s] %d 条" % (title, len(rows)), flush=True)
    for r in rows[:limit]:
        print("    - " + str(r)[:170], flush=True)
    if len(rows) > limit:
        print("    ... 还有 %d 条" % (len(rows) - limit), flush=True)


def main():
    conn = database.get_conn()
    warn = 0

    # ---------- A 商品 ----------
    sec("A. 商品")
    dist = conn.execute("SELECT IFNULL(category,'NULL'), count(*), sum(on_sale=1) "
                        "FROM products GROUP BY 1 ORDER BY 2 DESC").fetchall()
    print("  分类（总数/在售）：" + "，".join("%s %s/%s" % (r[0], r[1], r[2] or 0) for r in dist), flush=True)
    bad_cat = [dict(r) for r in conn.execute(
        "SELECT product_id, product_name, category, on_sale FROM products "
        "WHERE IFNULL(category,'') NOT IN ('手机卡','靓号')")]
    show("分类不是手机卡/靓号的商品（应为 0）", [(b["product_id"], b["category"], b["on_sale"], b["product_name"][:40]) for b in bad_cat])
    warn += len(bad_cat)

    bb_name = [dict(r) for r in conn.execute(
        "SELECT product_id, product_name, on_sale, sync_source FROM products "
        "WHERE category='手机卡' AND on_sale=1 AND (" +
        " OR ".join("product_name LIKE ?" for _ in BB_KW) + ")",
        tuple("%" + k + "%" for k in BB_KW)).fetchall()]
    show("在售手机卡里名称含宽带词（应为 0）", [(b["product_id"], b["product_name"][:50]) for b in bb_name])
    warn += len(bb_name)

    miss = conn.execute("SELECT count(*) FROM products WHERE on_sale=1 AND category='手机卡' "
                        "AND (monthly_fee IS NULL OR monthly_fee<=0 OR data_gb IS NULL OR data_gb<=0)").fetchone()[0]
    print("  在售手机卡缺月租/流量（不会进榜单）：%d" % miss, flush=True)

    # ---------- B 知识库 ----------
    sec("B. 顾客可见知识库块（customer / shared）")
    rows = conn.execute(
        "SELECT chunk_id, audience, heading, title, text FROM kb_chunks "
        "WHERE source='kb' AND IFNULL(audience,'agent') <> 'agent'").fetchall()
    print("  顾客可见块：%d" % len(rows), flush=True)
    bb_hits, secret_hits = [], []
    for r in rows:
        t = r["text"] or ""
        if any(k in t for k in BB_KW):
            bb_hits.append((r["chunk_id"], (r["heading"] or r["title"] or "")[:50], t.replace("\n", " ")[:120]))
        hs = [k for k in SECRET_KW if k in t]
        if hs:
            secret_hits.append((r["chunk_id"], ",".join(hs), t.replace("\n", " ")[:120]))
    show("含宽带字样的顾客可见块", bb_hits)
    show("含内部敏感词的顾客可见块（人工过目）", secret_hits)
    # 宽带块只有「只做手机流量卡，没有宽带业务」这类拒绝话术是正常的
    bb_bad = [h for h in bb_hits if "没有宽带业务" not in h[2] and "不办理宽带" not in h[2] and "不办宽带" not in h[2]]
    warn += len(bb_bad)

    # ---------- C 索引一致性 ----------
    sec("C. 索引一致性")
    n_chunk = conn.execute("SELECT count(*) FROM kb_chunks").fetchone()[0]
    n_fts = conn.execute("SELECT count(*) FROM kb_fts").fetchone()[0]
    n_emb = conn.execute("SELECT count(*) FROM embeddings").fetchone()[0]
    orphan_emb = conn.execute("SELECT count(*) FROM embeddings e WHERE NOT EXISTS "
                              "(SELECT 1 FROM kb_chunks c WHERE c.chunk_id=e.chunk_id)").fetchone()[0]
    orphan_fts = conn.execute("SELECT count(*) FROM kb_fts f WHERE NOT EXISTS "
                              "(SELECT 1 FROM kb_chunks c WHERE c.chunk_id=f.chunk_id)").fetchone()[0]
    todo_emb = conn.execute("SELECT count(*) FROM kb_chunks k WHERE NOT EXISTS "
                            "(SELECT 1 FROM embeddings e WHERE e.chunk_id=k.chunk_id)").fetchone()[0]
    print("  块 %d / FTS %d / 向量 %d；孤立向量 %d，孤立FTS %d，待补向量 %d" %
          (n_chunk, n_fts, n_emb, orphan_emb, orphan_fts, todo_emb), flush=True)
    if n_chunk != n_fts or orphan_emb or orphan_fts:
        warn += 1

    # ---------- D 检索自测 ----------
    sec("D. 检索自测（audience=customer）")
    for q in ("有没有宽带套餐", "怎么办宽带", "佣金怎么结算", "最便宜的卡推荐一下"):
        res = retrieve.text_search(q, k=4, audience="customer")
        print("  问：%s" % q, flush=True)
        for s, r in res:
            print("    %.3f [%s] %s | %s" % (s, r["audience"], r["heading"] or r["title"] or "",
                                             (r["text"] or "").replace("\n", " ")[:70]), flush=True)
        if any(r["audience"] == "agent" for _, r in res):
            print("    !! 出现 agent 内部块", flush=True)
            warn += 1

    # ---------- E 榜单自测 ----------
    sec("E. 榜单自测")
    rk = rank.get_rank()
    print("  全国榜候选：%d 条，前 3：" % rk["total"], flush=True)
    for it in rk["items"][:3]:
        print("    %s %s %s元/%sG 办理链接=%s" % (
            it["name"][:34], it["operator"], it["monthly_fee"], it["data_gb"],
            "有" if it["order_url"] else "无"), flush=True)
    if rk["total"] == 0:
        warn += 1

    conn.close()
    sec("结论")
    print("  需关注项：%d" % warn, flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print("体检脚本出错：%s" % e, flush=True)
        sys.exit(1)
