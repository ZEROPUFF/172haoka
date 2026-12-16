"""容器内启动前：从 R2 下载数据快照到本地，按环境变量生成 config.json。

容器磁盘是临时的，每次启动都是全新镜像，所以必须在这里重做两件事：
  1. 下载 haoka.db 到 backend 期望的 data/ 路径（检索代码零改动）
  2. 用 Worker 传进来的 secret 写 config.json（Key 不进镜像、不进 git）
"""
import datetime
import hashlib
import hmac
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

APP = Path("/app")
BACKEND = APP / "backend"
DB_PATH = APP / "data" / "haoka.db"
CFG_PATH = BACKEND / "config.json"


def _sig(key, msg):
    return hmac.new(key.encode(), msg.encode(), hashlib.sha256).digest()


def download():
    account = os.environ.get("R2_ACCOUNT_ID", "")
    bucket = os.environ.get("R2_BUCKET", "")
    key = os.environ.get("R2_OBJECT_KEY", "haoka.db")
    ak = os.environ.get("R2_ACCESS_KEY_ID", "")
    sk = os.environ.get("R2_SECRET_ACCESS_KEY", "")
    if not all((account, bucket, ak, sk)):
        raise RuntimeError("R2 环境变量缺失：ACCOUNT_ID/BUCKET/ACCESS_KEY/SECRET")

    now = datetime.datetime.now(datetime.timezone.utc)
    amzdate = now.strftime("%Y%m%dT%H%M%SZ")
    datestamp = now.strftime("%Y%m%d")
    region, service = "auto", "s3"
    host = "%s.r2.cloudflarestorage.com" % account
    path = "/%s/%s" % (bucket, key.lstrip("/"))
    payload_hash = hashlib.sha256(b"").hexdigest()  # GET 无 body
    canonical_headers = ("host:%s\nx-amz-content-sha256:%s\nx-amz-date:%s\n"
                         % (host, payload_hash, amzdate))
    signed = "host;x-amz-content-sha256;x-amz-date"
    canonical_req = "\n".join(["GET", path, "", canonical_headers, signed, payload_hash])
    scope = "%s/%s/%s/aws4_request" % (datestamp, region, service)
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amzdate, scope,
                         hashlib.sha256(canonical_req.encode()).hexdigest()])
    k = _sig(_sig(_sig(_sig("AWS4" + sk, datestamp), region), service), "aws4_request")
    sig = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    headers = {
        "Host": host,
        "X-Amz-Date": amzdate,
        "X-Amz-Content-Sha256": payload_hash,
        "Authorization": ("AWS4-HMAC-SHA256 Credential=%s/%s, SignedHeaders=%s, Signature=%s"
                          % (ak, scope, signed, sig)),
    }
    req = urllib.request.Request("https://%s%s" % (host, path), headers=headers, method="GET")
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = DB_PATH.with_suffix(".db.downloading")
    try:
        with urllib.request.urlopen(req, timeout=180) as resp, tmp.open("wb") as f:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
        tmp.replace(DB_PATH)
        print("snapshot downloaded: %.2f MB" % (DB_PATH.stat().st_size / 1048576), flush=True)
    except urllib.error.HTTPError as e:
        raise RuntimeError("R2 下载失败 HTTP %s: %s" %
                           (e.code, e.read().decode("utf-8", "replace")[:200])) from e


def write_config():
    """Key 从 Worker secrets 注入，镜像里只有占位符。"""
    cfg = {
        "_说明": "由容器启动脚本从环境变量生成，请勿在镜像内提交真实 Key。",
        "base_url": os.environ.get("LLM_BASE_URL", "https://api.deepseek.com/v1"),
        "model": os.environ.get("LLM_MODEL", "deepseek-chat"),
        "api_key": os.environ.get("LLM_API_KEY", ""),
        "temperature": 0.3,
        "max_tokens": 1200,
        "extra": {"thinking": {"type": "disabled"}},
        "embed": {
            "base_url": os.environ.get("EMBED_BASE_URL", "https://api.siliconflow.cn/v1"),
            "model": os.environ.get("EMBED_MODEL", "BAAI/bge-m3"),
            "api_key": os.environ.get("EMBED_API_KEY", ""),
            "batch": 16,
        },
        "proxy": "",
    }
    CFG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CFG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    print("config generated (llm=%s, embed=%s)"
          % (cfg["model"], cfg["embed"]["model"]), flush=True)


if __name__ == "__main__":
    try:
        write_config()
        download()
    except Exception as e:
        print("bootstrap failed: %s" % e, file=sys.stderr, flush=True)
        sys.exit(1)
