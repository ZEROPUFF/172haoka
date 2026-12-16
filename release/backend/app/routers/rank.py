"""流量卡性价比榜单（只读）。全国 Top10 / 按省份可发 Top10。"""
from fastapi import APIRouter

from ..services import rank as rank_svc

router = APIRouter(prefix="/api", tags=["rank"])


@router.get("/rank")
def get_rank(province: str = "", limit: int = 10):
    return rank_svc.get_rank(province or None, limit=limit)
