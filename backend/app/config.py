import json
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "config.json"

DEFAULT_CONFIG = {
    "llm": {"base_url": "", "model": "", "api_key": "", "extra": {}},
    "embed": {"base_url": "", "model": "", "api_key": ""},
    "audience": "agent",
}


def load_config():
    if not CONFIG_PATH.exists():
        return dict(DEFAULT_CONFIG)
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return dict(DEFAULT_CONFIG)


def save_config(cfg):
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


# 多套对话模型：llm_profiles 是真源，llm_active 指向当前用的那套。
# 旧的 "llm" 单对象保留为「激活项快照」，供直接读 config.json 的外部脚本
# 使用；llm_cfg() 一律以 profiles 为准，避免两份配置各改各的导致漂移。
LLM_PROFILE_FIELDS = ("base_url", "model", "api_key", "temperature",
                      "max_tokens", "extra")


def _normalize_profiles(c):
    """整理 profiles 列表；老配置（只有 llm）或空列表时造一套默认项。"""
    raw = c.get("llm_profiles")
    if isinstance(raw, list) and raw:
        out = []
        for i, p in enumerate(raw):
            if not isinstance(p, dict):
                continue
            d = {k: p[k] for k in LLM_PROFILE_FIELDS if k in p}
            pid = str(p.get("id") or ("p%d" % (i + 1))).strip()
            d["id"] = pid
            d["name"] = (str(p.get("name") or "").strip()
                         or str(d.get("model") or "").strip() or pid)
            out.append(d)
        if out:
            return out
    L = c.get("llm") or {}
    return [{"id": "default",
             "name": str(L.get("model") or "默认模型").strip(),
             **{k: L[k] for k in LLM_PROFILE_FIELDS if k in L}}]


def llm_profiles(c=None):
    return _normalize_profiles(c if c is not None else load_config())


def active_llm_id(c=None):
    c = c if c is not None else load_config()
    profiles = _normalize_profiles(c)
    aid = str(c.get("llm_active") or "").strip()
    if any(p["id"] == aid for p in profiles):
        return aid
    return profiles[0]["id"]


def llm_cfg(c=None):
    """当前激活的对话模型配置 —— 全项目唯一入口。

    优先读 llm_profiles + llm_active；旧配置只有单个 llm 对象时原样返回。
    问答、小红书、设置页测试连接都只调这里，切换模型不需要改任何调用点。
    """
    c = c if c is not None else load_config()
    raw = c.get("llm_profiles")
    if not (isinstance(raw, list) and raw):
        return c.get("llm") or {}
    profiles = _normalize_profiles(c)
    aid = active_llm_id(c)
    pick = next((p for p in profiles if p["id"] == aid), profiles[0])
    return {k: v for k, v in pick.items() if k not in ("id", "name")}


def profile_by_id(pid, c=None):
    """按 id 取一整套配置（含 id/name），用于「测试这一套」。"""
    c = c if c is not None else load_config()
    for p in _normalize_profiles(c):
        if p["id"] == str(pid):
            return dict(p)
    return None


def sync_llm_snapshot(c):
    """把激活项回写进旧的 llm 字段，保证外部读 config.json 不失效。"""
    c["llm"] = dict(llm_cfg(c))
    return c


def embed_cfg():
    c = load_config()
    return c.get("embed") or c.get("embedding") or {}


def is_configured():
    l = llm_cfg()
    return bool(l.get("base_url") and l.get("model") and l.get("api_key"))


# 后台 API（haoka.lot-ml.com）登录与同步所需的配置
def api_base():
    return (load_config().get("api") or "").rstrip("/") + "/"


def site_base():
    return (load_config().get("site") or "").rstrip("/") + "/"


# H5 详情接口（h5api.lot-ml.com）走哪个地址。默认直连，服务器出口被拦时
# 指向中转（如 .../api/<SECRET>/_h5）。
def h5api_base():
    return (load_config().get("h5api") or "https://h5api.lot-ml.com").rstrip("/") + "/"


def credentials():
    c = load_config()
    return c.get("username", ""), c.get("password", "")


def get(key, default=None):
    return load_config().get(key, default)


def proxy():
    """网络代理地址（如 http://127.0.0.1:10808）。空 = 用系统默认代理设置。"""
    return (load_config().get("proxy") or "").strip()


# 小红书判分与人格的默认值。设置页改的是 config.json 里的 "xhs"，
# 没写的字段一律回落到这里——用户可能只改权重、不动人格。
XHS_DEFAULTS = {
    "min_score": 2,
    "weights": {"办卡意图": 3, "流量需求": 2, "资费敏感": 2,
                "学生校园": 2, "异地流动": 1, "网络体验": 1},
    "tones": {
        "自然分享": "你是一个自己研究过号卡、换过几次卡的普通用户，在小红书顺手回帖，"
                    "语气像真实用户有感而发，亲切自然。",
        "理性数码": "你是懂行的数码博主，在小红书顺手回帖，语气客观、讲参数和性价比，"
                    "像在认真给建议而不是推销。",
        "省钱过来人": "你是精打细算的过来人，在小红书顺手回帖，语气像劝朋友避坑省钱，"
                      "带点生活经验感。",
        "在校学长": "你是在校大学生，在小红书顺手回帖，语气像同校学长学姐分享校园实用经验，"
                    "贴近宿舍 / 校园场景。",
    },
    "default_tone": "自然分享",
    "rotate_tone": True,
}


def _as_int(v, default):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def xhs_cfg():
    """小红书判定配置：阈值、六类信号权重、人格文案与默认/轮换。

    逐字段校验后返回，脏值（手改坏了 config.json）不会让判分崩掉。
    """
    raw = load_config().get("xhs") or {}
    if not isinstance(raw, dict):
        raw = {}

    weights = {}
    w = raw.get("weights") if isinstance(raw.get("weights"), dict) else {}
    for name, dv in XHS_DEFAULTS["weights"].items():
        weights[name] = max(0, _as_int(w.get(name, dv), dv))

    tones = {}
    t = raw.get("tones") if isinstance(raw.get("tones"), dict) else {}
    for name, dv in XHS_DEFAULTS["tones"].items():
        v = t.get(name)
        tones[name] = v if isinstance(v, str) and v.strip() else dv

    default_tone = raw.get("default_tone")
    if default_tone not in tones:
        default_tone = XHS_DEFAULTS["default_tone"]

    return {
        "min_score": max(0, _as_int(raw.get("min_score"), XHS_DEFAULTS["min_score"])),
        "weights": weights,
        "tones": tones,
        "default_tone": default_tone,
        "rotate_tone": bool(raw.get("rotate_tone", XHS_DEFAULTS["rotate_tone"])),
    }
