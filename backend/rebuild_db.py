"""清空数据库并从零重建（保留知识库文档与 meta 设置）。

流程：
  1. 备份现有 data/haoka.db 到 data/haoka-before-rebuild-<时间>.db
  2. 删除旧库（含 -wal/-shm），init_db 建新库
  3. 迁移 kb_docs（知识库文档）与 meta（H5 域名 / agent_sn 等）
  4. 重建知识库分块并补向量
  5. 之后运行 sync_once.py 拉取手机卡商品（同步内部会自动补详情、分块、向量）

用法（容器内 /app/backend 下）：
    python rebuild_db.py            # 只说明会做什么，不动任何数据
    python rebuild_db.py --yes      # 真正重建

不迁移的：products / product_details / product_specs / product_changes /
kb_chunks / kb_fts / embeddings / crawl_log / xhs_replies / bot_runs ——
商品与索引全部由 sync_once.py 重新拉取生成。
"""
import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from app import database
from app.services import chunks


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--yes", action="store_true", help="确认执行重建（不加只看说明）")
    args = ap.parse_args()

    db = database.DB_PATH
    conn = database.get_conn()
    try:
        n_docs = conn.execute("SELECT count(*) FROM kb_docs").fetchone()[0]
        n_prod = conn.execute("SELECT count(*) FROM products").fetchone()[0]
        docs = [dict(r) for r in conn.execute("SELECT * FROM kb_docs")]
        metas = [tuple(r) for r in conn.execute("SELECT k, v, updated_at FROM meta")]
    finally:
        conn.close()

    print("数据库：%s" % db, flush=True)
    print("将清空：商品 %d 条、全部索引/详情/日志；保留并迁移：知识库文档 %d 篇、meta %d 项" %
          (n_prod, n_docs, len(metas)), flush=True)
    if not args.yes:
        print("\n未执行任何修改。确认重建请加 --yes", flush=True)
        return 0

    # 1) 备份
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = db.with_name("haoka-before-rebuild-%s.db" % ts)
    src = sqlite3.connect(str(db))
    dst = sqlite3.connect(str(bak))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    print("已备份：%s" % bak, flush=True)

    # 2) 删除旧库文件，建新库
    for suffix in ("", "-wal", "-shm", "-journal"):
        p = Path(str(db) + suffix)
        if p.exists():
            p.unlink()
            print("已删除：%s" % p, flush=True)
    database.init_db()

    # 3) 迁移知识库文档与 meta
    conn = database.get_conn()
    try:
        for d in docs:
            cols = list(d.keys())
            conn.execute(
                "INSERT INTO kb_docs(%s) VALUES (%s)" %
                (",".join(cols), ",".join("?" * len(cols))),
                [d[c] for c in cols])
        for k, v, u in metas:
            conn.execute(
                "INSERT INTO meta(k, v, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v, updated_at=excluded.updated_at",
                (k, v, u))
        conn.commit()
    finally:
        conn.close()
    print("已迁移知识库文档 %d 篇、meta %d 项" % (len(docs), len(metas)), flush=True)

    # 4) 重建知识库分块并补向量
    res = chunks.rebuild()
    print("知识库分块：%s" % res, flush=True)
    from app.services import embed
    if embed.enabled():
        try:
            print("知识库向量：%s" % embed.run(), flush=True)
        except Exception as e:
            print("知识库补向量失败（稍后跑 sync_once.py 会一起补）：%s" % e, flush=True)
    else:
        print("未配置向量模型，跳过知识库向量", flush=True)

    print("\n新库已就绪。接着运行：python sync_once.py"
          "（拉取手机卡商品，自动补详情、分块、向量）", flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print("重建失败：%s" % e, flush=True)
        sys.exit(1)
