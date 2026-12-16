"""云端只读问答入口（部署到 backend/cloud_app.py）。

只注册 /api/ask、/api/ask/stream、/api/health 和静态页；
设置页、知识库编辑、商品同步、小红书等后台接口一律不注册，
避免公网暴露管理端。检索和提示词直接复用 backend/app 现有实现。
"""
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app import database
from app.routers import ask, rank

BASE_DIR = Path(__file__).resolve().parent
FRONTEND_DIR = BASE_DIR.parent / "frontend" / "dist"


@asynccontextmanager
async def lifespan(app: FastAPI):
    database.init_db()  # 幂等，只补列；本地副本可写
    yield


app = FastAPI(title="172号卡问答", lifespan=lifespan)
app.include_router(ask.router)
app.include_router(rank.router)


@app.get("/api/health")
def health():
    return {"ok": True}


if FRONTEND_DIR.exists():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="static")
