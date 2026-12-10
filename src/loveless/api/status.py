"""运行状态端点：/api/status 聚合 + /api/workdir 工作目录树。只聚合，无业务。

（M8 自 api.py 逐字拆出；状态决策树与文件树住在 services/board.py。）
"""

from __future__ import annotations

from .. import config
from ..core import LovelessRouter
from ..schemas import StatusResponse, WorkdirResponse
from ..services import board, room as bus

router = LovelessRouter()


@router.get("/api/status", response_model=StatusResponse)
def status() -> StatusResponse:
    live, age = bus.supervisor_status()
    return StatusResponse(
        room=config.ROOM,
        concurrency=config.MAX_CONCURRENCY,
        max_chain=config.MAX_CHAIN,
        heartbeat_min=config.HEARTBEAT_MIN,
        turn_timeout=config.TURN_TIMEOUT,
        work_dir=str(config.WORK_DIR),
        running=bus.running_turns(),
        totals=bus.totals(),
        supervisor_live=live,
        supervisor_age=age,
        latest_seq=bus.latest_seq(config.ROOM),
        members=board.member_views(),
    )


@router.get("/api/workdir", response_model=WorkdirResponse)
def workdir() -> WorkdirResponse:
    """看员工到底产出了什么（只列工作目录）。

    目录级剪枝：隐藏目录 / node_modules / __pycache__ 整个不进栈——
    原先 rglob("*") 会先把它们内部每个条目都枚举出来再丢弃。
    """
    return board.workdir()
