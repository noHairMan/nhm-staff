"""读模型服务：member_views 状态决策树 + workdir 文件树（M8 从 api.py 逐字移入）。

api 的两个读端点（/api/status、/api/workdir）从「数据怎么拼」里退出来，只剩
「解析→委托→序列化」。member_views 的拼装口径只有这里一份：实时状态来自调度器
写入的 queue_state，已读水位来自 cursors，两者拼起来才能区分「空闲且已读完」
「闲着但欠消息」「调度器根本没启动」。
多组合改造：member_views(room) 看的是**这个组合**的成员名单（悬空引用滤掉）——
同一个角色在两个组合里可以一个是 working、一个是 idle。
白名单边：board → groups, roles, room。
"""

from __future__ import annotations

from datetime import datetime, timezone
from os import scandir
from pathlib import Path

from .. import config
from ..schemas import Member, ReadState, WorkFile, WorkdirResponse
# bus：room 的旧名（原 api.py 的命名空间调用原样保留，读起来与基线逐字对得上）。
from . import groups, room as bus, roles


def _rel(p: Path, root: Path) -> str:
    """展示用相对路径（斜杠分隔）；不在 root 下就原样给绝对路径。"""
    q = p.relative_to(root) if p.is_relative_to(root) else p
    return str(q).replace("\\", "/")


def member_views(room: str) -> list[Member]:
    """组合 room 里每个成员的「在不在干活 + 读到哪了」汇总。

    状态来源分两层，互不混淆：
    - 实时状态来自调度器写入的 queue_state（排队/思考/冷却），调度器没跑就没有；
    - 已读水位来自 cursors，是持久事实：unread = 他还没处理的别人发言条数。
    两者拼起来才能区分「空闲且已读完」「闲着但欠消息」「调度器根本没启动」。
    """
    reg = roles.registry()
    names = groups.effective_roster(room, reg)
    states = bus.member_states(room)
    reads = bus.read_states(room, names)
    sup_live, _ = bus.supervisor_status()

    out: list[Member] = []
    for n in names:
        st = states.get(n)
        live = st.state if st else ""
        r = reads.get(n) or ReadState()
        if not sup_live:
            shown = "offline"           # queue_state 里残留的 running/queued 都是过期信息
        elif live == "running":
            shown = "working"
        elif live == "queued":
            shown = "queued"
        elif live == "retrying":
            shown = "cooldown"
        elif r.unread:
            shown = "waiting"           # 空闲但欠消息（没被 @ 到，或等他接手）
        else:
            shown = "idle"
        out.append(Member(name=n, status=shown,            # type: ignore[arg-type]
                          detail=st.detail if st else "",
                          read_seq=r.read_seq, unread=r.unread,
                          has_cursor=r.has_cursor, last_spoke=r.last_spoke))
    return out


def workdir() -> WorkdirResponse:
    """看员工到底产出了什么（只列工作目录）。

    目录级剪枝：隐藏目录 / node_modules / __pycache__ 整个不进栈——
    原先 rglob("*") 会先把它们内部每个条目都枚举出来再丢弃。
    """
    root = config.WORK_DIR
    items: list[WorkFile] = []
    if root.is_dir():
        dirs = [root]
        while dirs and len(items) < 400:
            with scandir(dirs.pop()) as it:
                for e in sorted(it, key=lambda x: x.name):
                    if e.name.startswith(".") or e.name in ("node_modules", "__pycache__"):
                        continue
                    if e.is_dir():
                        dirs.append(Path(e.path))
                    elif e.is_file():
                        st = e.stat()
                        items.append(WorkFile(
                            path=_rel(Path(e.path), root),
                            size=st.st_size,
                            mtime=datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
                            .isoformat(timespec="seconds"),
                        ))
                        if len(items) >= 400:
                            break
    return WorkdirResponse(root=str(root), files=items)
