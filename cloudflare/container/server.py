"""云端问答容器入口：只暴露只读问答，不带任何后台管理接口。

检索、提示词、来源标注全部复用 backend/app/services/ask.py，一行不改。
启动前由 fetch_snapshot.py 下载 R2 快照并生成 config.json。
"""
import sys
from pathlib import Path

APP = Path("/app")
BACKEND = APP / "backend"
sys.path.insert(0, str(BACKEND))

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from app.routers.ask import router as ask_router

app = FastAPI(title="172号卡问答", docs_url=None, redoc_url=None)
app.include_router(ask_router)


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/api/status")
def status():
    """给运维看：当前快照有多少数据，不带任何敏感字段。"""
    from app import config, database
    db = database.DB_PATH
    counts = {}
    try:
        conn = database.get_conn()
        try:
            for t in ("products", "kb_chunks", "embeddings", "product_details"):
                counts[t] = conn.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
        finally:
            conn.close()
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)
    return {
        "ok": True,
        "db": str(db),
        "db_mb": round(db.stat().st_size / 1048576, 2) if db.exists() else 0,
        "counts": counts,
        "llm_model": config.llm_cfg().get("model", ""),
        "embed_model": config.embed_cfg().get("model", ""),
    }
