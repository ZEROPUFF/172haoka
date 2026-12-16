"""清理商品库里的宽带数据（本项目只做流量卡，宽带通道已停用）。

用法（在容器内 /app/backend 下）：
    python prune_broadband.py          # 只统计，不删（默认）
    python prune_broadband.py --yes    # 先备份数据库，再真正删除

删除范围：products.category='宽带' 的商品，以及它们的详情、流量结构、
变更记录、检索分块、FTS 行和向量。
手机卡 / 靓号与知识库文档（kb_docs / source='kb' 的块）不受影响。
"""
import argparse
import sqlite3
import sys
from datetime import datetime

from app import database
from app.services import chunks


def count(conn, sql, args=()):
    return conn.execute(sql, args).fetchone()[0]


def backup_db():
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = database.DB_PATH.with_name("haoka-before-prune-%s.db" % ts)
    src_conn = sqlite3.connect(str(database.DB_PATH))
    dst_conn = sqlite3.connect(str(dst))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()
    return dst


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--yes", action="store_true", help="确认执行删除（不加只统计）")
    args = ap.parse_args()

    conn = database.get_conn()
    try:
        pids = [r[0] for r in conn.execute(
            "SELECT product_id FROM products WHERE category='宽带' ORDER BY product_id")]
        if not pids:
            print("没有 category='宽带' 的商品，无需清理", flush=True)
            return 0

        chunk_ids = [r[0] for r in conn.execute(
            "SELECT k.chunk_id FROM kb_chunks k WHERE k.source='product' "
            "AND CAST(k.doc_id AS INTEGER) IN (SELECT product_id FROM products WHERE category='宽带')")]
        stats = {
            "products_宽带": len(pids),
            "其中在售": count(conn, "SELECT count(*) FROM products WHERE category='宽带' AND on_sale=1"),
            "来源_旧宽带通道": count(conn, "SELECT count(*) FROM products WHERE category='宽带' AND IFNULL(sync_source,'')='kuanpro'"),
            "来源_手机卡通道混入": count(conn, "SELECT count(*) FROM products WHERE category='宽带' AND sync_source='products'"),
            "product_details": count(conn, "SELECT count(*) FROM product_details WHERE product_id IN (SELECT product_id FROM products WHERE category='宽带')"),
            "product_specs": count(conn, "SELECT count(*) FROM product_specs WHERE product_id IN (SELECT product_id FROM products WHERE category='宽带')"),
            "product_changes": count(conn, "SELECT count(*) FROM product_changes WHERE product_id IN (SELECT product_id FROM products WHERE category='宽带')"),
            "kb_chunks": len(chunk_ids),
        }
        # 向量 / FTS 按收集到的 chunk_id 分批统计，避免 SQL 变量个数上限
        emb = fts = 0
        for i in range(0, len(chunk_ids), 400):
            part = chunk_ids[i:i + 400]
            marks = ",".join("?" * len(part))
            emb += count(conn, "SELECT count(*) FROM embeddings WHERE chunk_id IN (%s)" % marks, part)
            fts += count(conn, "SELECT count(*) FROM kb_fts WHERE chunk_id IN (%s)" % marks, part)
        stats["embeddings"] = emb
        stats["kb_fts"] = fts

        for k, v in stats.items():
            print("  %-24s %s" % (k + "：", v), flush=True)
        if not args.yes:
            print("\n以上为统计结果，未做任何修改。确认清理请加 --yes", flush=True)
            return 0

        conn.close()
        conn = None
        bak = backup_db()
        print("\n已备份数据库：%s" % bak, flush=True)

        conn = database.get_conn()
        # 1) 商品本体与附属表
        conn.execute("DELETE FROM product_changes WHERE product_id IN (SELECT product_id FROM products WHERE category='宽带')")
        conn.execute("DELETE FROM product_details WHERE product_id IN (SELECT product_id FROM products WHERE category='宽带')")
        conn.execute("DELETE FROM product_specs WHERE product_id IN (SELECT product_id FROM products WHERE category='宽带')")
        conn.execute("DELETE FROM products WHERE category='宽带'")
        # 2) 检索块 / FTS / 向量（分批复用外层收集的 chunk_ids）
        for i in range(0, len(chunk_ids), 400):
            part = chunk_ids[i:i + 400]
            marks = ",".join("?" * len(part))
            conn.execute("DELETE FROM kb_fts WHERE chunk_id IN (%s)" % marks, part)
            conn.execute("DELETE FROM embeddings WHERE chunk_id IN (%s)" % marks, part)
            conn.execute("DELETE FROM kb_chunks WHERE chunk_id IN (%s)" % marks, part)
        conn.commit()
        # 3) 兜底：按 products 现状重建商品分块（只删不存在的块及向量，不重算已存在的）
        res = chunks.rebuild_products(conn)
        conn.close()
        conn = None
        print("清理完成，索引兜底：%s" % res, flush=True)
        print("剩余商品分类：", end="", flush=True)
        conn = database.get_conn()
        for r in conn.execute("SELECT category, count(*) FROM products GROUP BY category ORDER BY 2 DESC"):
            print(" %s=%s" % (r[0], r[1]), end="")
        print(flush=True)
        return 0
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print("清理失败：%s" % e, flush=True)
        sys.exit(1)
