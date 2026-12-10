"""群聊调度器：监听新消息 → 决定唤醒谁 → 限并发跑一轮 → 按 @提及接力。

一个进程撑起全部组合：每个组合一个 Supervisor（组合名即房间名，互不串扰），
Fleet 负责跟随组合表启停它们。员工轮次丢线程池（真正的重活在 claude CLI 子进程里，
本进程只是编排）。

唤醒规则（防失控的核心，全部只在**本组合成员**内生效——跨组合点名视同路人）：
- 管理员/系统发言 → chain 归零，被 @ 的组内成员醒；没人 @ 时由组内 wake_on='*'
  的值班角色接手，没有值班角色才退而求其次全组。
- 员工发言 → 只有被他 @ 到的组内成员醒，chain+1；chain 超过 MAX_CHAIN 就熔断并播报。
- 心跳（可选）→ 闲置超过 N 分钟唤醒组内值班角色自查进展。
"""

from __future__ import annotations

import queue
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .. import config
from ..services import groups, protocol, roles, room as bus
from . import worker


class Supervisor:
    """一个组合的调度器：room = 组合名，roster = 组内现存角色（悬空引用被滤掉）。"""

    def __init__(self, room: str | None = None) -> None:
        self.room = room or config.ROOM
        self.pending: queue.Queue[tuple[str, str, int]] = queue.Queue()
        self.queued: set[str] = set()
        self.dropped: set[str] = set()   # 排队/轮次期间被去重吞掉的唤醒请求
        self.retry_at: dict[str, tuple[float, str, int]] = {}  # who -> (可再唤醒时刻, trigger, chain)
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.seen_id: str | None = bus.last_id(self.room)
        self.last_activity = time.time()
        self.pool = ThreadPoolExecutor(
            max_workers=max(1, config.MAX_CONCURRENCY), thread_name_prefix="turn")

    def roster(self) -> list[str]:
        """组内真实能上岗的成员（成员 ∩ 现存角色）。取用只此一处，别再各房自己过滤。"""
        return groups.effective_roster(self.room)

    # ---- 入队 -----------------------------------------------------
    def enqueue(self, who: str, trigger: str, chain: int) -> None:
        if chain > config.MAX_CHAIN or self.stop.is_set():   # 停机后不再排新活
            return
        with self.lock:
            if who in self.queued:
                # 正在排队/轮次中：记一笔「本次请求被吞」，轮次结束后补醒，
                # 否则 dispatch 已把消息计为已扫，唤醒意图就永久丢了。
                self.dropped.add(who)
                return
            self.queued.add(who)
        self.pending.put((who, trigger, chain))
        bus.set_member_state(self.room, who, "queued", trigger)

    def _due_retries(self) -> None:
        """到点的失败重试重新入队（429 冷却结束后补跑，不丢消息也不热循环）。"""
        now = time.time()
        for who, (at, trigger, chain) in list(self.retry_at.items()):
            left = int(at - now)
            if left > 0:
                bus.set_member_state(self.room, who, "retrying", f"退避冷却 {left}s · {trigger}")
                continue
            del self.retry_at[who]
            self.enqueue(who, trigger, chain)

    # ---- 把新消息翻译成唤醒动作 ----------------------------------
    def dispatch(self) -> int:
        # 只处理 kind=msg：sys/error 播报绝不触发唤醒，否则「失败→系统消息→又唤醒→又失败」会无限循环
        new = [m for m in bus.since(self.room, self.seen_id) if m.kind == "msg"]
        if not new:
            return 0
        self.seen_id = new[-1].id
        # registry() 按 roles_version 缓存失效：主循环每秒跳一次，逐条消息重新解码角色纯属浪费
        reg = roles.registry()
        roster = groups.effective_roster(self.room, reg)
        leaders = [n for n in roster if reg[n].is_leader and roles.wakeable(reg[n])]

        for m in new:
            if m.sender == config.HUMAN_SENDER or m.meta.get("human"):
                chain = 0
                self.last_activity = time.time()
                targets = protocol.extract_mentions(m.body, roster)
                if m.meta.get("mentions"):
                    targets = [t for t in m.meta["mentions"] if t in roster]
                if not targets:
                    targets = leaders or roster
                for w in targets:
                    if roles.wakeable(reg.get(w)):
                        self.enqueue(w, f"{m.sender}发言", chain + 1)
            else:
                chain = int(m.meta.get("chain", 0))
                if chain >= config.MAX_CHAIN:
                    bus.post(
                        self.room, config.SYSTEM_SENDER,
                        f"接力已到 {config.MAX_CHAIN} 层上限，自动推进已暂停；等待管理员发言即可继续。",
                        "sys", {"chain": 0},
                    )
                    continue
                for w in (m.meta.get("mentions") or protocol.extract_mentions(m.body, roster)):
                    if w == m.sender or w not in roster:
                        continue
                    if roles.wakeable(reg.get(w)):
                        self.enqueue(w, f"{m.sender} 点名", chain + 1)
                # wake_on='*' 的角色（通常是值班角色）监督每一条员工发言
                for w in leaders:
                    if w != m.sender:
                        self.enqueue(w, f"监督 {m.sender}", chain + 1)
        return len(new)

    def heartbeat(self) -> None:
        if config.HEARTBEAT_MIN <= 0:
            return
        idle = time.time() - self.last_activity
        if idle < config.HEARTBEAT_MIN * 60:
            return
        self.last_activity = time.time()
        reg = roles.registry()
        roster = groups.effective_roster(self.room, reg)
        leaders = [n for n in roster if reg[n].is_leader and roles.wakeable(reg[n])]
        eligible = [n for n in roster if roles.wakeable(reg[n])]
        for w in (leaders or eligible)[:1]:
            self.enqueue(w, f"心跳自查（已闲置 {idle / 60:.0f} 分钟）", 1)

    # ---- 主循环 ---------------------------------------------------
    def catch_up(self) -> int:
        """开机补跑：上次失败/退出留下的未读消息不会自己触发唤醒
        （dispatch 只认新到的消息），这里主动把有积压的组内成员排一次队。"""
        n = 0
        reg = roles.registry()
        for name in groups.effective_roster(self.room, reg):
            if not roles.wakeable(reg[name]):
                continue
            backlog = [m for m in bus.since(self.room, bus.get_cursor(self.room, name))
                       if m.sender != name and m.kind == "msg"]
            if backlog:
                self.enqueue(name, f"开机补跑（{len(backlog)} 条未读）", 1)
                n += 1
        if n:
            bus.post(self.room, config.SYSTEM_SENDER,
                     f"发现 {n} 个员工有未读积压，已自动补跑（不用重发指令）。", "sys")
        return n

    def run(self, once: bool = False) -> None:
        stale = bus.reap_stale_turns()
        if stale:
            bus.post(self.room, config.SYSTEM_SENDER,
                     f"已回收 {stale} 个上一次异常退出留下的轮次。", "sys")
        names = self.roster()
        if not names:
            bus.post(self.room, config.SYSTEM_SENDER,
                     f"组合「{self.room}」还没有成员。打开网页的「组合」页勾选角色，"
                     f"或 `uv run loveless group-add {self.room} --members 角色名`。", "sys")
        else:
            bus.post(self.room, config.SYSTEM_SENDER,
                     f"调度器上线：房间 {self.room}，成员 {', '.join(names)}，"
                     f"并发 {config.MAX_CONCURRENCY}，接力上限 {config.MAX_CHAIN} 层。", "sys")
        self.catch_up()
        next_beat = 0.0
        while not self.stop.is_set():
            # 判活阈值 20s，心跳每 5s 写一次就够——省掉主循环每秒一次 SQLite 写
            if time.time() >= next_beat:
                bus.beat()
                next_beat = time.time() + 5.0
            self.dispatch()
            self._due_retries()
            self.heartbeat()
            drained = False
            while True:
                try:
                    who, trigger, chain = self.pending.get_nowait()
                except queue.Empty:
                    break
                drained = True
                self.pool.submit(self._run_one, who, trigger, chain)
            if once:
                if not drained:            # 队列与接力都已收敛
                    break
                self.pool.shutdown(wait=True, cancel_futures=False)
                self.pool = ThreadPoolExecutor(
                    max_workers=max(1, config.MAX_CONCURRENCY), thread_name_prefix="turn")
                continue                     # 回主循环再扫一遍新消息
            self.stop.wait(1.0 if not drained else 0.2)
        if not once:
            # 不等：在场轮次已由 request_stop 杀掉 claude 子进程，线程瞬间收尾；
            # 排队未跑的直接取消。等就是 Ctrl+C 卡「正在停止」的那个 bug。
            self.pool.shutdown(wait=False, cancel_futures=True)

    def shutdown(self) -> None:
        """Ctrl+C / 退出的统一入口：停主循环 + 杀在场 claude + 取消排队轮次。

        在场轮次线程会因子进程被杀立刻收尾（游标不动，重启自动补跑），所以全程不等待。
        """
        self.stop.set()
        worker.request_stop()
        self.pool.shutdown(wait=False, cancel_futures=True)

    def _run_one(self, who: str, trigger: str, chain: int) -> None:
        bus.set_member_state(self.room, who, "running", trigger)
        try:
            role = roles.load(who)
            if role is None:
                bus.set_member_state(self.room, who, "idle", "角色已删除")
                return
            res = worker.run_turn(role, self.room, self.roster(), trigger, chain=chain)
            self.last_activity = time.time()
            if res["state"] in ("failed", "timeout"):
                # 排一次冷却后的补跑（429 会给出建议等待秒数）。
                # 消息未读水位没动，补跑会自动带上；不再靠系统播报触发，避免热循环。
                cooldown = _parse_retry_after(res.get("error", ""))
                with self.lock:
                    self.retry_at[who] = (time.time() + cooldown, trigger, chain)
                bus.set_member_state(self.room, who, "retrying",
                                     f"{cooldown:.0f}s 后重试 · {(res.get('error') or '')[:60]}")
            else:
                bus.set_member_state(self.room, who, "idle", res["state"])
        except Exception as e:  # 编排层兜底：一个员工炸掉不该拖死整个群聊
            bus.post(self.room, config.SYSTEM_SENDER,
                     f"{who} 轮次异常：{type(e).__name__}: {e}", "error")
        finally:
            with self.lock:
                self.queued.discard(who)
                recheck = who in self.dropped
                self.dropped.discard(who)
            # 防丢唤醒：轮次期间到的新消息可能被 enqueue 因"已在队列"吞掉，
            # 这里补一次队（run_turn 若无新未读会直接空转返回，不花钱）。
            if recheck:
                self.enqueue(who, "轮次中新增消息补跑", chain)


class Fleet:
    """多组合的调度队：每个组合一个 Supervisor（组合名即房间名），跟随组合表启停。

    - sync() 对照 groups.list_names()：新组合起一个 Supervisor 线程，被删的组合停掉。
      每秒跳一次，组合页的增删在 1s 内生效，不用重启调度器。
    - 并发预算按组合各自生效：每组合一个线程池（各自 MAX_CONCURRENCY 上限）；跨组合
      另有 worker 的全局最小调用间隔节流兜底，上游配额不会被 N 个组合打穿。
    - bus.beat / reap_stale_turns 是全库共享的：多个 Supervisor 重复跳/扫是幂等的
      （先到者收走，后到者零收），不值得为省这点重复做协调。
    """

    def __init__(self) -> None:
        self.sups: dict[str, Supervisor] = {}
        self.threads: dict[str, threading.Thread] = {}
        self.stop = threading.Event()

    def sync(self) -> None:
        """对齐组合表 → Supervisor 集合。增删都在这里，线程只增不抢。"""
        names = set(groups.list_names())
        for gone in sorted(set(self.sups) - names):
            self.sups.pop(gone).shutdown()
            self.threads.pop(gone, None)
        for fresh in sorted(names - set(self.sups)):
            sup = Supervisor(room=fresh)
            th = threading.Thread(target=sup.run, daemon=True, name=f"turn-{fresh}")
            self.sups[fresh] = sup
            self.threads[fresh] = th
            th.start()

    def run(self, once: bool = False) -> None:
        # 空表兜底（老库升级/全新库）：先有入口组合，再对齐 Supervisor 集合
        groups.ensure_default()
        self.sync()
        if not once:
            while not self.stop.is_set():
                self.sync()          # 组合页增删 → 1s 内起停对应 Supervisor
                self.stop.wait(1.0)
            return
        # once：各房间的收敛线程自己会退（Supervisor.run(once=True)），全退即收工
        while True:
            self.sync()
            alive = [t for t in self.threads.values() if t.is_alive()]
            if not alive:
                break
            for t in alive:
                t.join(0.5)

    def shutdown(self) -> None:
        self.stop.set()
        for sup in self.sups.values():
            sup.shutdown()
        self.sups.clear()
        self.threads.clear()


def _parse_retry_after(err: str) -> float:
    m = re.search(r"retry in (\d+)\s*s", err or "", re.I)
    if m:
        return min(max(float(m.group(1)), 20), config.RETRY_COOLDOWN_CAP)
    return config.RETRY_COOLDOWN


def main(once: bool = False) -> int:
    """只跑调度器（网页请单独起：uv run loveless api）。"""
    config.ensure_dirs()
    fleet = Fleet()
    try:
        fleet.run(once=once)
    except KeyboardInterrupt:
        fleet.shutdown()
        print("\n已停止调度器。")
    return 0
