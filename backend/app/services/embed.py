"""向量化：把 kb_chunks 转成向量存进 embeddings 表。

后端是「OpenAI 兼容」的 /embeddings 接口，硅基流动/阿里百炼/智谱/Ollama 都能用。
没有 numpy：几百个块纯 Python 算余弦足够，上万条再换。

写库策略（2026-11-16 改）：逐批算、逐批 commit。以前是「一次性算完全部待补块
→ 最后统一写入」，某一批偶发 400/429 就整体抛错，前面算过的全部白费；如果这次
调用跟在全量重建后面（重建已清空 embeddings），结果就是整张向量表空着。
现在每批独立落库，单批失败重试 3 次，仍失败只跳过这一批，其余照常完成。
"""
import datetime as dt
import json
import math
import struct
import time
import urllib.request
import urllib.error
from .. import config
from . import common


def enabled():
    e = config.embed_cfg()
    return bool(e.get("api_key")) and bool(e.get("base_url"))


def _post(url, payload, api_key, timeout=60, retries=3):
    """单批请求，带重试。4xx（除 429）是参数/配额问题，重试没有意义，直接抛。"""
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url, data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json", "Authorization": "Bearer " + api_key},
                method="POST")
            with common.urlopen_direct(req, timeout=timeout) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    import gzip
                    raw = gzip.decompress(raw)
            return json.loads(raw.decode())
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = (e.read() or b"")[:200].decode("utf-8", "ignore")
            except Exception:
                pass
            last = RuntimeError("向量接口 HTTP %s：%s" % (e.code, detail))
            if e.code < 500 and e.code != 429:
                raise last from e
        except Exception as e:          # 超时、连接重置、DNS 抖动
            last = e
        if attempt + 1 < retries:
            time.sleep(1.5 * (2 ** attempt))   # 1.5s / 3s
    raise last


def _embed_batch(texts):
    """一批文本 → 一批向量。返回条数必须严格对齐，否则宁可报错也不静默少算。"""
    e = config.embed_cfg()
    if not enabled():
        raise RuntimeError("embedding 未配置 api_key / base_url")
    base = e["base_url"].rstrip("/")
    model = e.get("model", "BAAI/bge-m3")
    res = _post(base + "/embeddings",
                {"model": model, "input": texts, "encoding_format": "float"},
                e["api_key"])
    items = sorted(res.get("data") or [], key=lambda d: d.get("index", 0))
    if len(items) != len(texts):
        raise RuntimeError("向量接口返回 %d 条，期望 %d 条" % (len(items), len(texts)))
    return [it["embedding"] for it in items]


def embed_texts(texts):
    """给检索/自检用的便捷入口：按配置 batch 切批，任一批失败即整体失败。"""
    e = config.embed_cfg()
    batch = max(1, int(e.get("batch", 16)))
    out = []
    for i in range(0, len(texts), batch):
        out.extend(_embed_batch(texts[i:i + batch]))
    return out


def pack(vec):
    return struct.pack("<%df" % len(vec), *vec)


def unpack(blob):
    return list(struct.unpack("<%df" % (len(blob) // 4), blob))


def cosine(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def run(rebuild=False, check=False, conn=None):
    from .. import database
    own = conn is None
    conn = conn or database.get_conn()
    e = config.embed_cfg()
    model = e.get("model", "BAAI/bge-m3")
    batch = max(1, int(e.get("batch", 16)))
    try:
        if check:
            v = embed_texts(["广电飞花卡 29元192G"])[0]
            return {"ok": True, "model": model, "dim": len(v)}
        if rebuild:
            conn.execute("DELETE FROM embeddings")
            conn.commit()
        have = {r[0] for r in conn.execute("SELECT chunk_id FROM embeddings")}
        todo = [(r["chunk_id"], r["source"], r["text"])
                for r in conn.execute("SELECT chunk_id, source, text FROM kb_chunks")
                if r["chunk_id"] not in have]
        if not todo:
            return {"done": len(have), "new": 0}

        ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        written, errors = 0, []
        total_batches = (len(todo) + batch - 1) // batch
        print("[向量] 待补 %d 条，共 %d 批（每批 %d）…" % (len(todo), total_batches, batch), flush=True)
        for i in range(0, len(todo), batch):
            group = todo[i:i + batch]
            try:
                vecs = _embed_batch([t[2] for t in group])
            except Exception as ex:
                # 这一批没算出来就先留空，下次 run() 会自动补；其它批必须继续
                errors.append({"batch": i // batch + 1, "of": total_batches,
                               "size": len(group), "error": str(ex)[:200]})
                continue
            for (cid, source, _), v in zip(group, vecs):
                conn.execute(
                    "INSERT OR REPLACE INTO embeddings(chunk_id, source, model, dim, vec, created_at)"
                    " VALUES (?,?,?,?,?,?)",
                    (cid, source, model, len(v), pack(v), ts))
            conn.commit()               # 每批落库：中途失败不会连累已完成的批次
            written += len(group)
            b = i // batch + 1
            if b % 10 == 0 or b == total_batches:
                print("[向量] 进度 %d/%d 批，已写 %d 条，失败 %d 批" %
                      (b, total_batches, written, len(errors)), flush=True)

        out = {"done": len(have) + written, "new": written}
        if errors:
            out["failed_batches"] = len(errors)
            out["errors"] = errors[:5]
        return out
    finally:
        if own:
            conn.close()
