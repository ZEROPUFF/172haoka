"""服务器端一次性自动同步：登录态失效时自动识别验证码重新登录，再同步商品与索引。

用法（在容器内 /app/backend 下）：
    python sync_once.py

流程：
  1. 校验 token；401 时抓验证码图，用当前对话模型的视觉能力识别，自动登录并写回 token.json
  2. 同步手机卡/靓号（products 通道）
  3. 同步宽带（kuanpro 通道）
  4. 两个通道内部都会补抓详情、重建分块、增量补向量
退出码：0 成功；1 同步失败；2 多次登录仍失败
"""
import base64
import json
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

from app import config, database
from app.services import common, kuanpro_sync, products

LOGIN_RETRIES = 5


def log(msg):
    print("[%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg), flush=True)


# ---------- 登录态 ----------

def token_ok():
    """用轻量接口验证现有 token 是否可用；无 token / 401 返回 False。"""
    try:
        res = common.api("api/HaoKa/H5Dns")
        return isinstance(res, dict) and res.get("code") == 0
    except common.TokenExpired:
        return False
    except Exception as e:
        # 网络抖动不等于 token 失效，交给后面的同步步骤报错
        log("校验 token 时网络异常：%s" % e)
        return True


def read_captcha_with_vision(png_path):
    """把验证码图片发给当前激活的对话模型，让它只回验证码字符。"""
    profile = config.llm_cfg() or {}
    base = (profile.get("base_url") or "").strip().rstrip("/")
    model = (profile.get("model") or "").strip()
    key = (profile.get("api_key") or "").strip()
    if not (base and model and key):
        raise RuntimeError("config.json 里没有可用的对话模型，无法识别验证码")

    raw = open(png_path, "rb").read()
    data_url = "data:image/png;base64," + base64.b64encode(raw).decode()

    body = {
        "model": model,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text",
                 "text": "这是一张登录验证码图片。请只输出图片中的 4 位验证码字符（字母和数字），"
                         "不要输出任何解释、标点或空格。"},
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        }],
        "temperature": 0,
        "max_tokens": 1200,
    }
    req = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=90) as r:
        res = json.loads(r.read().decode("utf-8", "replace"))
    msg = (res.get("choices") or [{}])[0].get("message") or {}
    reply = (msg.get("content") or "").strip()
    # 只保留字母数字；去掉模型可能带出的 ** 等修饰
    cleaned = re.sub(r"[^A-Za-z0-9]", "", reply)
    if len(cleaned) == 4:
        return cleaned
    m = re.search(r"[A-Za-z0-9]{4}", cleaned)
    if m:
        return m.group(0)
    raise RuntimeError("模型没有给出 4 位验证码：%r" % reply[:80])


def auto_login():
    """抓验证码 → 视觉识别 → 登录，失败自动换图重试。"""
    last_err = ""
    for i in range(1, LOGIN_RETRIES + 1):
        try:
            png_path = common.get_captcha()
            code = read_captcha_with_vision(png_path)
            ok, info = common.login(code)
            if ok:
                log("自动登录成功（第 %d 次尝试）" % i)
                return True
            last_err = str(info)
            log("登录未通过（第 %d 次，识别=%s）：%s" % (i, code, last_err))
        except Exception as e:
            last_err = str(e)
            log("登录尝试出错（第 %d 次）：%s" % (i, e))
        time.sleep(1)
    raise RuntimeError("自动登录失败：%s" % last_err)


def ensure_login(force=False):
    if not force and token_ok():
        return
    log("登录态不可用，开始自动登录…")
    auto_login()


# ---------- 同步 ----------

def summarize(res):
    if not isinstance(res, dict):
        return str(res)
    keep = {k: res.get(k) for k in
            ("total", "inserted", "updated", "unchanged", "offsale", "changes", "index") if k in res}
    return json.dumps(keep, ensure_ascii=False)[:800]


def run_products():
    """走 sync_stream 是为了能打阶段日志：整个同步最慢的是收尾（补详情+补向量），
    以前用 products.sync() 静默跑几分钟，看起来就像登录成功后卡死。"""
    res, err = None, None
    for ev in products.sync_stream():
        t = ev.get("type")
        if t == "start":
            log("手机卡拉取完成，共 %s 条，开始入库…" % ev.get("total"))
        elif t == "progress":
            cur, total = ev.get("current", 0), ev.get("total", 0)
            if cur % 500 == 0 or cur == total:
                log("手机卡入库 %s/%s" % (cur, total))
        elif t == "details":
            log("手机卡入库完成，开始收尾：补抓详情 → 重建分块 → 增量补向量（最慢的一步，可能几分钟）…")
        elif t == "done":
            res = ev
            log("手机卡同步完成：" + summarize(ev))
        elif t == "error":
            err = ev
    if err:
        if err.get("error") == "token_expired":
            raise common.TokenExpired(err.get("message", ""))
        raise RuntimeError(err.get("message", "手机卡同步失败"))
    return res


def run_kuanpro():
    result = None
    err = None
    for ev in kuanpro_sync.sync_stream():
        t = ev.get("type")
        if t == "done":
            result = ev
            log("宽带同步完成：" + summarize(ev))
        elif t == "error":
            err = ev
        elif t in ("start", "details"):
            log("宽带同步 %s：%s" % (t, ev.get("total", "") or ev.get("status", "")))
    if err:
        raise common.TokenExpired(err.get("message", "")) if err.get("error") == "token_expired" else RuntimeError(err.get("message", "宽带同步失败"))
    return result


def run_channel(fn, label):
    """单个通道同步；若中途 token 失效则重新登录后再跑一次。"""
    try:
        return fn()
    except common.TokenExpired as e:
        log("%s同步提示登录失效：%s，重新登录后重试" % (label, e))
        ensure_login(force=True)
        return fn()


def main():
    database.init_db()
    ensure_login()

    run_channel(run_products, "手机卡")
    run_channel(run_kuanpro, "宽带")

    log("全部同步结束")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:
        log("同步失败：%s" % e)
        sys.exit(1)
