"""cli 启动守卫用例：up 的 API 就绪盯梢（fail-fast，不留无后端空壳）"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

from loveless.cli import _wait_api_ready


def t_up_api_ready_watch_truth_table() -> None:
    """盯梢四态：已就绪/中途就绪 → True；线程先死/超时未就绪 → False。

    真实语境：uvicorn 绑定失败只在 api 线程里 sys.exit（started 恒 False、线程死），
    这个 False 就是 up fail-fast 的扳机。
    """
    # 就绪立即返回，不等满超时
    ok = SimpleNamespace(started=True)
    th_ok = SimpleNamespace(is_alive=lambda: True)
    t0 = time.monotonic()
    assert _wait_api_ready(ok, th_ok, timeout_s=2.0)
    assert time.monotonic() - t0 < 1.0, "已就绪却没立即返回"

    # 线程死了还没就绪 = 绑定失败 → False（这是本守卫要抓的主形态）
    dead = SimpleNamespace(started=False)
    assert not _wait_api_ready(dead, SimpleNamespace(is_alive=lambda: False), timeout_s=2.0)

    # 活着但超时仍未就绪 → False，不能吊死主线程
    hang = SimpleNamespace(started=False)
    assert not _wait_api_ready(hang, SimpleNamespace(is_alive=lambda: True), timeout_s=0.05)

    # 迟到的就绪：started 由 uvicorn 线程置 True，盯梢要在窗口内逮到
    late = SimpleNamespace(started=False)
    flip = threading.Timer(0.02, setattr, args=(late, "started", True))
    flip.start()
    try:
        assert _wait_api_ready(late, SimpleNamespace(is_alive=lambda: True), timeout_s=2.0)
    finally:
        flip.join()
