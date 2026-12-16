"""把本机问答所需的数据导出成 SQLite 快照，推到 Cloudflare R2，并通知云端重载。

用法：
    python cloudflare/publish_snapshot.py            # 导出 + 上传 + 通知重载
    python cloudflare/publish_snapshot.py --dry-run  # 只导出到本地，不上传

凭证从 cloudflare/r2.env 读取（不进 git）。格式见 r2.env.example。

为什么是快照而不是 D1：问答检索是 3541 块全表 TF-IDF + 13MB 向量余弦，
D1 的按行查询模型跑不动；Container 里直接挂本地 SQLite，检索代码零改动。
"""
import argparse
import datetime
import hashlib
import hmac
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE_DB = ROOT / "data" / "haoka.db"
ENV_FILE = Path(__file__).resolve().parent / "r2.env"

# 问答链路真正用到的表。其余（xhs_replies / product_changes / crawl_log /
# bot_runs / product_specs / kb_fts 影子表）一概不推。
TABLES = ("products", "kb_chunks", "embeddings", "product_details", "meta")


def load_env():
    """先读文件，再用环境变量覆盖（方便 CI / 命令行临时指定）。"""
    cfg = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip().strip('"').strip("'")
    for k in ("R2_ACCOUNT_ID", "R2_BUCKET", "R2_ACCESS_KEY_ID",
              "R2_SECRET_ACCESS_KEY", "WORKER_URL", "WORKER_ADMIN_TOKEN",
              "R2_OBJECT_KEY"):
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    cfg.setdefault("R2_OBJECT_KEY", "haoka.db")
    return cfg


def build_snapshot(out_path: Path):
    """从源库复制白名单表到新库，保证是干净的单文件 SQLite。"""
    if not SOURCE_DB.exists():
        raise FileNotFoundError(SOURCE_DB)
    if out_path.exists():
        out_path.unlink()
    src = sqlite3.connect(str(SOURCE_DB))
    dst = sqlite3.connect(str(out_path))
    try:
        src.row_factory = sqlite3.Row
        # 先建表（原样搬 DDL，保住主键/索引/类型）
        ddl = src.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' AND name IN (%s)"
            % ",".join("?" * len(TABLES)), TABLES).fetchall()
        for row in ddl:
            dst.execute(row["sql"])
        idx = src.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL "
            "AND tbl_name IN (%s)" % ",".join("?" * len(TABLES)), TABLES).fetchall()
        for row in idx:
            try:
                dst.execute(row["sql"])
            except sqlite3.Error:
                pass  # 索引依赖的列若不在快照里，跳过
        # 再搬数据
        for table in TABLES:
            cols = [r[1] for r in src.execute("PRAGMA table_info(%s)" % table)]
            rows = src.execute("SELECT %s FROM %s" %
                               (",".join('"%s"' % c for c in cols), table)).fetchall()
            ph = ",".join("?" * len(cols))
            dst.executemany(
                "INSERT OR REPLACE INTO %s (%s) VALUES (%s)" %
                (table, ",".join('"%s"' % c for c in cols), ph),
                [tuple(r[c] for c in cols) for r in rows])
            print("  %-18s %d 行" % (table, len(rows)))
        dst.execute("PRAGMA journal_mode=DELETE")
        dst.commit()
    finally:
        src.close()
        dst.close()
    return out_path.stat().st_size


def _sig(key, msg):
    return hmac.new(key.encode(), msg.encode(), hashlib.sha256).digest()


def _aws_headers(cfg, method, path, payload):
    """R2 的 S3 兼容接口需要 SigV4。region 固定 auto。"""
    now = datetime.datetime.now(datetime.timezone.utc)
    amzdate = now.strftime("%Y%m%dT%H%M%SZ")
    datestamp = now.strftime("%Y%m%d")
    region, service = "auto", "s3"
    host = "%s.r2.cloudflarestorage.com" % cfg["R2_ACCOUNT_ID"]
    canonical_uri = path
    canonical_query = ""
    payload_hash = hashlib.sha256(payload).hexdigest()
    canonical_headers = (
        "host:%s\nx-amz-content-sha256:%s\nx-amz-date:%s\n"
        % (host, payload_hash, amzdate))
    signed_headers = "host;x-amz-content-sha256;x-amz-date"
    canonical_req = "\n".join([method, canonical_uri, canonical_query,
                               canonical_headers, signed_headers, payload_hash])
    scope = "%s/%s/%s/aws4_request" % (datestamp, region, service)
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256", amzdate, scope,
        hashlib.sha256(canonical_req.encode()).hexdigest()])
    k_date = _sig("AWS4" + cfg["R2_SECRET_ACCESS_KEY"], datestamp)
    k_region = _sig(k_date, region)
    k_service = _sig(k_region, service)
    k_signing = _sig(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode(), hashlib.sha256).hexdigest()
    return {
        "Host": host,
        "X-Amz-Date": amzdate,
        "X-Amz-Content-Sha256": payload_hash,
        "Authorization": ("AWS4-HMAC-SHA256 Credential=%s/%s, "
                          "SignedHeaders=%s, Signature=%s"
                          % (cfg["R2_ACCESS_KEY_ID"], scope, signed_headers, signature)),
    }


def upload_to_r2(cfg, snapshot: Path):
    payload = snapshot.read_bytes()
    path = "/%s/%s" % (cfg["R2_BUCKET"], cfg["R2_OBJECT_KEY"].lstrip("/"))
    headers = _aws_headers(cfg, "PUT", path, payload)
    headers["Content-Type"] = "application/octet-stream"
    url = "https://%s%s" % (headers["Host"], path)
    req = urllib.request.Request(url, data=payload, headers=headers, method="PUT")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            print("  上传完成 HTTP %s，%d 字节" % (resp.status, len(payload)))
    except urllib.error.HTTPError as e:
        raise RuntimeError("R2 上传失败 HTTP %s: %s" %
                           (e.code, e.read().decode("utf-8", "replace")[:300])) from e


def notify_reload(cfg):
    """让云端容器下次请求时重启并重新拉快照。没配就跳过。"""
    url = cfg.get("WORKER_URL", "").rstrip("/")
    token = cfg.get("WORKER_ADMIN_TOKEN", "")
    if not url or not token:
        print("  未配 WORKER_URL / WORKER_ADMIN_TOKEN，跳过重载通知")
        return
    req = urllib.request.Request(
        url + "/admin/reload", data=b"{}", method="POST",
        headers={"Content-Type": "application/json", "X-Admin-Token": token})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            print("  云端重载已通知 HTTP %s" % resp.status)
    except urllib.error.HTTPError as e:
        raise RuntimeError("重载通知失败 HTTP %s: %s" %
                           (e.code, e.read().decode("utf-8", "replace")[:200])) from e


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只导出，不上传")
    ap.add_argument("--keep", default="", help="把快照额外保存到指定路径")
    args = ap.parse_args()

    cfg = load_env()
    tmpdir = tempfile.mkdtemp(prefix="haoka-snapshot-")
    snap = Path(tmpdir) / "haoka.db"
    try:
        print("导出快照 ->", snap)
        size = build_snapshot(snap)
        print("  快照 %.2f MB" % (size / 1048576))
        if args.keep:
            shutil.copy2(snap, args.keep)
            print("  另存 ->", args.keep)
        if args.dry_run:
            print("dry-run：不上传，不通知")
            return
        missing = [k for k in ("R2_ACCOUNT_ID", "R2_BUCKET",
                               "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY")
                   if not cfg.get(k)]
        if missing:
            raise RuntimeError("r2.env 缺少：" + ", ".join(missing))
        print("上传到 R2 ...")
        upload_to_r2(cfg, snap)
        print("通知云端重载 ...")
        notify_reload(cfg)
        print("完成。")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("发布失败：%s" % e, file=sys.stderr)
        sys.exit(1)
