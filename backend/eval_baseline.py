# """基线评估：用 eval_set_labeled.json 跑原检索的命中率。
#
# 只读脚本，不修改任何生产代码和数据库。
# 用法（在 backend 目录下）：
#     python eval_baseline.py
# """
# import json
# import sys
# import time
# from pathlib import Path
#
# # 让脚本能 import app.*
# sys.path.insert(0, str(Path(__file__).parent))
#
# from app.services import retrieve
#
# EVAL_FILE = Path(__file__).parent.parent / "eval_set_labeled.json"
# def safe_vector(q):
#     time.sleep(0.5)
#     try:
#         return [r["chunk_id"] for _, r in retrieve.vector_search(q, k=6)]
#     except Exception as e:
#         print(f"  vector 失败 query: {q!r} -> {type(e).__name__}: {e}")
#         return []
#
#
#
#
#
# def parse_gold(gold_chunk_id: str) -> list[str]:
#     """gold 可能是 'kb:xxx:3' 或 'product:4779'，统一转成可比较的字符串。"""
#     if not gold_chunk_id:
#         return []
#     return [gold_chunk_id]
#
#
# def run():
#     cases = json.loads(EVAL_FILE.read_text(encoding="utf-8"))
#
#     chunk_cases = [c for c in cases if c.get("kind") == "chunk"]
#     product_cases = [c for c in cases if c.get("kind") == "product"]
#
#     print(f"总用例 {len(cases)}：chunk {len(chunk_cases)}，product {len(product_cases)}\n")
#
#     # ---------- chunk 类：三种检索对比 ----------
#     methods = {
#         "text": lambda q: [r["chunk_id"] for _, r in retrieve.text_search(q, k=6)],
#         "vector": safe_vector,
#         "hybrid": lambda q: [d["row"]["chunk_id"] for d in retrieve.hybrid(q, k=6)],
#     }
#
#     print("=== chunk 类检索命中（gold 在 top-6 内即算命中）===")
#     for name, fn in methods.items():
#         hits = 0
#         fails = []
#         for c in chunk_cases:
#             gold = parse_gold(c.get("gold_chunk_id"))
#             try:
#                 got = fn(c["q"])
#             except Exception as e:
#                 print(f"  [{c['q']}] {name} 出错: {type(e).__name__}: {e}")
#                 continue
#             if set(gold) & set(got):
#                 hits += 1
#             else:
#                 fails.append((c, got))
#         print(f"{name}: {hits}/{len(chunk_cases)}")
#         for c, got in fails:
#             print(f"  失手 [{c['q']}] gold={c['gold_chunk_id']} got={got[:3]}")
#
#     # ---------- product 类：结构化过滤 ----------
#     print("\n=== product 类命中（gold product_id 在 top-10 内即算命中）===")
#     hits = 0
#     fails = []
#     for c in product_cases:
#         gold = parse_gold(c.get("gold_chunk_id"))
#         # gold 形如 "product:4779"，取出 4779
#         gold_ids = {g.split(":")[1] for g in gold if ":" in g}
#         try:
#             constraints = retrieve.parse_constraints(c["q"])
#             rows = retrieve.product_rows(constraints, limit=10)
#             got_ids = {str(r["product_id"]) for r in rows}
#         except Exception as e:
#             print(f"  [{c['q']}] product 出错: {e}")
#             continue
#         if gold_ids & got_ids:
#             hits += 1
#         else:
#             fails.append((c, list(got_ids)[:5]))
#     print(f"product: {hits}/{len(product_cases)}")
#     for c, got in fails:
#         print(f"  失手 [{c['q']}] gold={c['gold_chunk_id']} got={got}")
#
#
# if __name__ == "__main__":
#     # run()
#
#     import json
#     from app import database
#
#     conn = database.get_conn()
#
#     products = [dict(r) for r in conn.execute("SELECT * FROM products").fetchall()]
#     json.dump(products, open("products_dump.json", "w", encoding="utf-8"), ensure_ascii=False, indent=2)
#
#     # 如果还要 chunk 检索，取消下面注释
#     # chunks = [dict(r) for r in conn.execute("SELECT * FROM kb_chunks").fetchall()]
#     # json.dump(chunks, open("chunks_dump.json", "w", encoding="utf-8"), ensure_ascii=False, indent=2)
#
#     conn.close()
#     print("products:", len(products))
import json

chunks = json.load(open("chunks_dump.json", encoding="utf-8"))
embeddings = json.load(open("embeddings_dump.json", encoding="utf-8"))
questions = json.load(open("eval_set_labeled.json", encoding="utf-8"))

chunk_ids = {c["chunk_id"] for c in chunks}
emb_ids = {e["chunk_id"] for e in embeddings}

print("chunks:", len(chunks), "embeddings:", len(embeddings))
print("chunk 和 embedding 的 id 完全对应:", chunk_ids == emb_ids)

# 看 gold 在不在 chunks 里
missing = []
for q in questions:
    if q.get("kind") == "chunk":
        gold = q.get("gold_chunk_id")
        if gold and gold not in chunk_ids:
            missing.append((q["q"], gold))
print("gold 不在 chunks 里的:", len(missing))
for m in missing:
    print("  ", m)
