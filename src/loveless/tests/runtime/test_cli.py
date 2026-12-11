"""cli 启动守卫用例：up 的 API 就绪盯梢（fail-fast，不留无后端空壳）"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from loveless.cli import _wait_api_started


async def t_up_api_ready_watch_truth_table() -> None:
    """盯梢四态：已就绪/中途就绪 → True；serve 任务先死/超时未就绪 → False。

    真实语境：uvicorn 在 serve 协程里绑定失败会 sys.exit（started 恒 False、任务结束），
    这个 False 就是 up fail-fast 的扳机。
    """
    # 就绪立即返回，不等满超时
    ok = SimpleNamespace(started=True)
    t0 = time.monotonic()
    assert await _wait_api_started(ok, died=lambda: False, timeout_s=2.0)
    assert time.monotonic() - t0 < 1.0, "已就绪却没立即返回"

    # serve 任务死了还没就绪 = 绑定失败 → False（这是本守卫要抓的主形态）
    dead = SimpleNamespace(started=False)
    assert not await _wait_api_started(dead, died=lambda: True, timeout_s=2.0)

    # 活着但超时仍未就绪 → False，不能吊死主循环
    hang = SimpleNamespace(started=False)
    assert not await _wait_api_started(hang, died=lambda: False, timeout_s=0.05)

    # 迟到的就绪：started 由 serve 任务置 True，盯梢要在窗口内逮到
    late = SimpleNamespace(started=False)

    async def flip_late() -> None:
        await asyncio.sleep(0.02)
        late.started = True

    flip = asyncio.create_task(flip_late())
    try:
        assert await _wait_api_started(late, died=lambda: False, timeout_s=2.0)
    finally:
        flip.cancel()
