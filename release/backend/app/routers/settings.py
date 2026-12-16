"""设置 API：配置读写、测试大模型、后台登录（取验证码→填 code）、外挂导入入口。"""
import base64
from fastapi import APIRouter, Body, HTTPException
from .. import config, database
from ..services import common, llm as llm_svc
from ..presets import PRESETS_LLM, PRESETS_EMBED

router = APIRouter(prefix="/api", tags=["settings"])


def _normalize(c):
    """兼容旧配置：向量模型曾用 embedding 作键名，统一映射为 embed（供前端读写）。

    映射后丢掉旧键——否则 _mask 只脱敏 embed，embedding 里的 api_key 会明文回传前端。
    """
    c = dict(c)
    if "embed" not in c and isinstance(c.get("embedding"), dict):
        c["embed"] = c["embedding"]
    c.pop("embedding", None)
    return c


def _mask(cfg):
    c = dict(cfg)
    # 顶层凭据脱敏：password 是 haoka 后台密码，绝不能明文回传前端
    if c.get("password"):
        c["password"] = "***已配置***"
    # llm / embed 的 api_key 同样脱敏
    for key in ("llm", "embed"):
        if isinstance(c.get(key), dict) and c[key].get("api_key"):
            c[key] = dict(c[key])
            c[key]["api_key"] = "***已配置***"
    # 多套模型里每一套的 key 也要脱敏，否则 /api/settings 会把明文带出去
    if isinstance(c.get("llm_profiles"), list):
        ps = []
        for p in c["llm_profiles"]:
            if not isinstance(p, dict):
                continue
            q = dict(p)
            if q.get("api_key"):
                q["api_key"] = "***已配置***"
            ps.append(q)
        c["llm_profiles"] = ps
    return c


@router.get("/settings")
def get_settings():
    c = _normalize(config.load_config())
    # 老配置只有单个 llm：这里临时造一套返回给前端，不写盘，等用户保存。
    c["llm_profiles"] = config.llm_profiles(c)
    c["llm_active"] = config.active_llm_id(c)
    return {"config": _mask(c),
            "presets": {"llm": PRESETS_LLM, "embed": PRESETS_EMBED}}


@router.post("/settings")
def save_settings(body: dict = Body(...)):
    cur = _normalize(config.load_config())
    for top in ("llm", "embed"):
        if top in body and isinstance(body[top], dict):
            d = dict(cur.get(top, {}))
            for k, v in body[top].items():
                if k == "api_key" and (v is None or v == "" or v == "***已配置***"):
                    continue  # 传空串/脱敏串 = 不改原值
                d[k] = v
            cur[top] = d

    # 多套对话模型：llm_profiles 是真源，llm_active 指向当前用的那套。
    # 前端提交整份列表；api_key 为空或脱敏串时按 id 保留原有真实值，
    # 否则用户只是改个温度就会把 Key 清空。
    has_profiles = isinstance(body.get("llm_profiles"), list)
    if has_profiles:
        old = {p["id"]: p for p in config.llm_profiles(cur)}
        new = []
        for i, p in enumerate(body["llm_profiles"]):
            if not isinstance(p, dict):
                continue
            d = {k: p[k] for k in config.LLM_PROFILE_FIELDS if k in p}
            pid = str(p.get("id") or ("p%d" % (i + 1))).strip()
            d["id"] = pid
            d["name"] = str(p.get("name") or d.get("model") or pid).strip()
            key = p.get("api_key")
            if not key or key == "***已配置***":
                prev = old.get(pid, {})
                if not prev.get("api_key"):
                    # 老配置第一次拆成多套时 id 会变（default → p1），只按 id
                    # 找会丢 Key。同一服务商（base_url 或 model 一致）可安全
                    # 继承，不同服务商的 Key 绝不互相串。
                    prev = next((q for q in old.values()
                                 if q.get("api_key")
                                 and (q.get("base_url") == d.get("base_url")
                                      or q.get("model") == d.get("model"))), {})
                if prev.get("api_key"):
                    d["api_key"] = prev["api_key"]
                else:
                    d.pop("api_key", None)
            new.append(d)
        if not new:
            raise HTTPException(status_code=400, detail="至少保留一套模型配置")
        cur["llm_profiles"] = new
        ids = [p["id"] for p in new]
        want = str(body.get("llm_active") or "").strip()
        cur["llm_active"] = (want if want in ids else
                             cur.get("llm_active") if cur.get("llm_active") in ids
                             else ids[0])
    elif "llm" in body and isinstance(body["llm"], dict) and cur.get("llm_profiles"):
        # 旧表单只改了单个 llm：同步进激活项，别让两份配置各改各的
        for p in cur["llm_profiles"]:
            if p["id"] == config.active_llm_id(cur):
                for k, v in body["llm"].items():
                    if k in config.LLM_PROFILE_FIELDS:
                        p[k] = v
                break
    if has_profiles or (cur.get("llm_profiles") and "llm" in body):
        config.sync_llm_snapshot(cur)

    if "audience" in body:
        cur["audience"] = body["audience"]
    # 小红书判定配置（阈值 / 权重 / 人格）：与 llm 一样按键覆盖，
    # 前端只传改动的部分也不会把其余字段抹掉
    if isinstance(body.get("xhs"), dict):
        d = dict(cur.get("xhs") or {})
        d.update(body["xhs"])
        cur["xhs"] = d
    # 网络代理 / 后台站点等顶层字段
    for field in ("proxy", "api", "site", "note"):
        if field in body:
            cur[field] = body[field]
    # 顶层凭据：前端回传脱敏串或留空时，保留原值，避免覆盖真实密码
    for field in ("password", "username"):
        if field in body:
            v = body[field]
            if not v or v == "***已配置***":
                body[field] = cur.get(field)
            else:
                cur[field] = v
    config.save_config(cur)
    return {"ok": True}


@router.post("/settings/llm-active")
def set_llm_active(body: dict = Body(...)):
    """聊天页切换模型：只改激活项，不重传整份配置。

    每次调用都现读 config，所以切换后下一条问答就生效，不需要重启后端。
    老配置原本只有单个 llm 时，这里顺手把 profiles 正式落盘。
    """
    cur = _normalize(config.load_config())
    profiles = config.llm_profiles(cur)
    pid = str(body.get("id") or "").strip()
    if pid not in [p["id"] for p in profiles]:
        raise HTTPException(status_code=400, detail="没有这个模型配置")
    cur["llm_profiles"] = profiles
    cur["llm_active"] = pid
    config.sync_llm_snapshot(cur)
    config.save_config(cur)
    return {"ok": True, "active": pid,
            "model": config.llm_cfg(cur).get("model", "")}


@router.post("/settings/test-llm")
def test_llm(body: dict = Body(...)):
    """测当前编辑的这一套，不写盘 —— 多套配置下「测试」不该顺手改配置。

    profile_id 指定基准配置（含真实 api_key），body.llm 是表单里尚未保存的
    改动，覆盖上去再测；两者都没有就用当前激活项。
    """
    cur = config.load_config()
    pid = str(body.get("profile_id") or "").strip()
    cfg = config.profile_by_id(pid, cur) if pid else None
    if cfg is None:
        cfg = dict(config.llm_cfg(cur))
    ov = body.get("llm")
    if isinstance(ov, dict):
        for k, v in ov.items():
            if k == "api_key" and (not v or v == "***已配置***"):
                continue
            cfg[k] = v
    if not (cfg.get("base_url") and cfg.get("model") and cfg.get("api_key")):
        raise HTTPException(status_code=400, detail="还没填完整的 LLM 配置")
    try:
        ans = llm_svc.call_llm([
            {"role": "system", "content": "你是测试助手，只回复'可用'两个字。"},
            {"role": "user", "content": "ping"},
        ], cfg)
        return {"ok": True, "reply": (ans or "")[:50]}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/captcha")
def captcha():
    try:
        png = common.get_captcha()
        b64 = base64.b64encode(open(png, "rb").read()).decode()
        return {"ok": True, "image": "data:image/png;base64," + b64}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/login")
def login(code: dict = Body(...)):
    try:
        ok, d = common.login(code.get("code", ""))
        if not ok:
            raise HTTPException(status_code=400, detail=d or "登录失败")
        return {"ok": True, "user": d}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
