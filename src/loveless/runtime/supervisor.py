"""群聊调度器：监听新消息 → 决定唤醒谁 → 限并发跑一轮 → 按 @提及接力。

一个事件循环撑起全部组合：每个组合一个 Supervisor 任务（组合名即房间名，互不串扰），
Fleet 负责跟随组合表启停它们。员工轮次是 loop 上的子任务（真正的重活在 claude CLI
子进程里，本进程只是编排）；所有 bus/库/文件调用都经 asyncio.to_thread 下放线程。

唤醒规则（防失控的核心，全部只在**本组合成员**内生效——跨组合点名视同路人）：
- 管理员/系统发言 → chain 归零，被 @ 的组内成员醒；没人 @ 时由组内 wake_on='*'
  的值班角色接手，没有值班角色才退而求其次全组。
- 员工发言 → 只有被他 @ 到的组内成员醒，chain+1；chain 超过 MAX_CHAIN 就熔断并播报。
- 心跳（可选）→ 闲置超过 N 分钟唤醒组内值班角色自查进展。
"""

from __future__ import annotations

import asyncio
import re
import threading
import time

from .. import config
from ..services import groups, masking, profiles as settings, protocol, roles, room as bus
from . import worker


class Supervisor:
    """一个组合的调度器：room = 组合名，roster = 组内现存角色（悬空引用被滤掉）。

    queued/dropped/retry_at 只在事件循环线程上变更，且没有哪段「检查后行动」的
    窗口里含 await——旧版的 threading.Lock 因此拆掉。self.stop 仍是 threading.Event：
    shutdown 从任意线程/收尾路径置位，主循环每跳轮询它。
    """

    def __init__(self, room: str | None = None) -> None:
        self.room = room or config.ROOM
        self.pending: asyncio.Queue[tuple[str, str, int]] = asyncio.Queue()
        self.queued: set[str] = set()
        self.dropped: set[str] = set()   # 排队/轮次期间被去重吞掉的唤醒请求
        self.retry_at: dict[str, tuple[float, str, int]] = {}  # who -> (可再唤醒时刻, trigger, chain)
        self.stop = threading.Event()
        self.seen_id: str | None = None          # run() 开局才取——构造期不碰库（测试才敢随手 new）
        self.last_activity = time.time()
        self._slots = asyncio.Semaphore(max(1, config.MAX_CONCURRENCY))
        self._turn_tasks: set[asyncio.Task] = set()

    def roster(self) -> list[str]:
        """组内真实能上岗的成员（成员 ∩ 现存角色）。取用只此一处，别再各房自己过滤。"""
        return groups.effective_roster(self.room)

    # ---- 入队 -----------------------------------------------------
    async def enqueue(self, who: str, trigger: str, chain: int) -> None:
        if chain > config.MAX_CHAIN or self.stop.is_set():   # 停机后不再排新活
            return
        if who in self.queued:
            # 正在排队/轮次中：记一笔「本次请求被吞」，轮次结束后补醒，
            # 否则 dispatch 已把消息计为已扫，唤醒意图就永久丢了。
            self.dropped.add(who)
            return
        self.queued.add(who)
        self.pending.put_nowait((who, trigger, chain))
        await asyncio.to_thread(bus.set_member_state, self.room, who, "queued", trigger)

    async def _due_retries(self) -> None:
        """到点的失败重试重新入队（429 冷却结束后补跑，不丢消息也不热循环）。"""
        now = time.time()
        for who, (at, trigger, chain) in list(self.retry_at.items()):
            left = int(at - now)
            if left > 0:
                await asyncio.to_thread(bus.set_member_state, self.room, who, "retrying",
                                        f"退避冷却 {left}s · {trigger}")
                continue
            del self.retry_at[who]
            await self.enqueue(who, trigger, chain)

    # ---- 把新消息翻译成唤醒动作 ----------------------------------
    async def dispatch(self) -> int:
        # 只处理 kind=msg：sys/error 播报绝不触发唤醒，否则「失败→系统消息→又唤醒→又失败」会无限循环
        new = [m for m in await asyncio.to_thread(bus.since, self.room, self.seen_id)
               if m.kind == "msg"]
        if not new:
            return 0
        self.seen_id = new[-1].id
        # registry() 按 roles_version 缓存失效：主循环每秒跳一次，逐条消息重新解码角色纯属浪费
        reg = await asyncio.to_thread(roles.registry)
        roster = await asyncio.to_thread(groups.effective_roster, self.room, reg)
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
                        await self.enqueue(w, f"{m.sender}发言", chain + 1)
            else:
                chain = int(m.meta.get("chain", 0))
                if chain >= config.MAX_CHAIN:
                    await asyncio.to_thread(
                        bus.post, self.room, config.SYSTEM_SENDER,
                        f"接力已到 {config.MAX_CHAIN} 层上限，自动推进已暂停；等待管理员发言即可继续。",
                        "sys", {"chain": 0})
                    continue
                for w in (m.meta.get("mentions") or protocol.extract_mentions(m.body, roster)):
                    if w == m.sender or w not in roster:
                        continue
                    if roles.wakeable(reg.get(w)):
                        await self.enqueue(w, f"{m.sender} 点名", chain + 1)
                # wake_on='*' 的角色（通常是值班角色）监督每一条员工发言
                for w in leaders:
                    if w != m.sender:
                        await self.enqueue(w, f"监督 {m.sender}", chain + 1)
        return len(new)

    async def heartbeat(self) -> None:
        if config.HEARTBEAT_MIN <= 0:
            return
        idle = time.time() - self.last_activity
        if idle < config.HEARTBEAT_MIN * 60:
            return
        self.last_activity = time.time()
        reg = await asyncio.to_thread(roles.registry)
        roster = await asyncio.to_thread(groups.effective_roster, self.room, reg)
        leaders = [n for n in roster if reg[n].is_leader and roles.wakeable(reg[n])]
        eligible = [n for n in roster if roles.wakeable(reg[n])]
        for w in (leaders or eligible)[:1]:
            await self.enqueue(w, f"心跳自查（已闲置 {idle / 60:.0f} 分钟）", 1)

    # ---- 主循环 ---------------------------------------------------
    async def catch_up(self) -> int:
        """开机补跑：上次失败/退出留下的未读消息不会自己触发唤醒
        （dispatch 只认新到的消息），这里主动把有积压的组内成员排一次队。"""
        n = 0
        reg = await asyncio.to_thread(roles.registry)
        for name in await asyncio.to_thread(groups.effective_roster, self.room, reg):
            if not roles.wakeable(reg[name]):
                continue
            cur = await asyncio.to_thread(bus.get_cursor, self.room, name)
            backlog = [m for m in await asyncio.to_thread(bus.since, self.room, cur)
                       if m.sender != name and m.kind == "msg"]
            if backlog:
                await self.enqueue(name, f"开机补跑（{len(backlog)} 条未读）", 1)
                n += 1
        if n:
            await asyncio.to_thread(bus.post, self.room, config.SYSTEM_SENDER,
                                    f"发现 {n} 个员工有未读积压，已自动补跑（不用重发指令）。", "sys")
        return n

    async def run(self, once: bool = False) -> None:
        stale = await asyncio.to_thread(bus.reap_stale_turns)
        if stale:
            await asyncio.to_thread(bus.post, self.room, config.SYSTEM_SENDER,
                                    f"已回收 {stale} 个上一次异常退出留下的轮次。", "sys")
        if self.seen_id is None:
            self.seen_id = await asyncio.to_thread(bus.last_id, self.room)   # 开局定水位，赶在播报之前
        names = await asyncio.to_thread(self.roster)
        if not names:
            await asyncio.to_thread(bus.post, self.room, config.SYSTEM_SENDER,
                                    f"组合「{self.room}」还没有成员。打开网页的「组合」页勾选角色，"
                                    f"或 `uv run loveless group-add {self.room} --members 角色名`。", "sys")
        else:
            await asyncio.to_thread(bus.post, self.room, config.SYSTEM_SENDER,
                                    f"调度器上线：房间 {self.room}，成员 {', '.join(names)}，"
                                    f"并发 {config.MAX_CONCURRENCY}，接力上限 {config.MAX_CHAIN} 层。", "sys")
        await self.catch_up()
        next_beat = 0.0
        while not self.stop.is_set():
            # 判活阈值 20s，心跳每 5s 写一次就够——省掉主循环每秒一次 SQLite 写
            if time.time() >= next_beat:
                await asyncio.to_thread(bus.beat)
                next_beat = time.time() + 5.0
            await self.dispatch()
            await self._due_retries()
            await self.heartbeat()
            drained = False
            while True:
                try:
                    who, trigger, chain = self.pending.get_nowait()
                except asyncio.QueueEmpty:
                    break
                drained = True
                t = asyncio.create_task(self._run_one(who, trigger, chain), name=f"turn-{who}")
                self._turn_tasks.add(t)
                t.add_done_callback(self._turn_tasks.discard)
            if once:
                if not drained:            # 队列与接力都已收敛
                    break
                # 收敛等待：轮次任务全落地再回主循环再扫一遍新消息（旧池 shutdown(wait=True) 的位置）
                await asyncio.gather(*list(self._turn_tasks), return_exceptions=True)
                self._turn_tasks.clear()
                self._slots = asyncio.Semaphore(max(1, config.MAX_CONCURRENCY))   # 旧池重建的 parity
                continue
            # 非 once 模式绝不 await 轮次任务：等一个 30 分钟的轮次会把 beat/dispatch/heartbeat
            # 全堵死，20s 判活阈值直接把全员判成离线。
            await asyncio.sleep(1.0 if not drained else 0.2)
        # （非 once）收尾不等：在场轮次的孩子进程已被 request_stop 杀树收尾；
        # 排队轮次在拿到槽位后看到停机位直接退出；asyncio.run 收尾时兜底取消残余任务。

    def shutdown(self) -> None:
        """Ctrl+C / 退出的统一入口：停主循环 + 杀在场 claude + 让排队轮次自动短路。

        全程不等待：_kill_pid 发射后不返回，在场轮次的孩子进程已死、轮次任务按失败收尾
        （游标不动，重启自动补跑）；排队的轮次拿到槽位后看到停机位直接退出；
        残余任务由 asyncio.run 收尾兜底取消。保持 sync：收尾路径与测试都从同步语境调它。
        """
        self.stop.set()
        worker.request_stop()

    async def _run_one(self, who: str, trigger: str, chain: int) -> None:
        role = None
        try:
            async with self._slots:        # 信号量随取消确定释放（旧线程池做不到这一点）
                if self.stop.is_set() or worker.stopping():
                    return                 # parity with pool.shutdown(cancel_futures=True)
                await asyncio.to_thread(bus.set_member_state, self.room, who, "running", trigger)
                role = await asyncio.to_thread(roles.load, who)
                if role is None:
                    await asyncio.to_thread(bus.set_member_state, self.room, who, "idle", "角色已删除")
                    return
                roster = await asyncio.to_thread(groups.effective_roster, self.room)
                res = await worker.run_turn(role, self.room, roster, trigger, chain=chain)
                self.last_activity = time.time()
                if res["state"] in ("failed", "timeout"):
                    # 排一次冷却后的补跑（429 会给出建议等待秒数）。
                    # 消息未读水位没动，补跑会自动带上；不再靠系统播报触发，避免热循环。
                    cooldown = _parse_retry_after(res.get("error", ""))
                    self.retry_at[who] = (time.time() + cooldown, trigger, chain)
                    await asyncio.to_thread(bus.set_member_state, self.room, who, "retrying",
                                            f"{cooldown:.0f}s 后重试 · {(res.get('error') or '')[:60]}")
                else:
                    await asyncio.to_thread(bus.set_member_state, self.room, who, "idle", res["state"])
        except asyncio.CancelledError:
            raise                          # run_turn 已尽力收尾轮次行；这里不再写库
        except Exception as e:  # 编排层兜底：一个员工炸掉不该拖死整个群聊
            # 旧版 supervisor.py 的裸播报是脱敏漏洞，这里修掉：名单带上生效密钥
            secrets = [*masking.ambient_secrets()]
            if role is not None:
                secrets += [*masking.secret_values(role)]
                try:
                    eff = await asyncio.to_thread(settings.effective_llm, role)   # 只解析一次
                    secrets += [s for s in (eff.auth_token, eff.api_key) if s]
                except Exception:
                    pass
            detail = masking.mask_secrets(f"{type(e).__name__}: {e}", secrets)
            await asyncio.to_thread(bus.post, self.room, config.SYSTEM_SENDER,
                                    f"{who} 轮次异常：{detail}", "error")
        finally:
            self.queued.discard(who)
            recheck = who in self.dropped
            self.dropped.discard(who)
            # 防丢唤醒：轮次期间到的新消息可能被 enqueue 因"已在队列"吞掉，
            # 这里补一次队（run_turn 若无新未读会直接空转返回，不花钱）。
            if recheck:
                await self.enqueue(who, "轮次中新增消息补跑", chain)   # enqueue 自己的停机闸管收尾


class Fleet:
    """多组合的调度队：每个组合一个 Supervisor 任务（组合名即房间名），跟随组合表启停。

    - sync() 对照 groups.list_names()：新组合起一个 Supervisor 任务，被删的组合停掉。
      每秒跳一次，组合页的增删在 1s 内生效，不用重启调度器。
    - 并发预算按组合各自生效：每组合一个 Semaphore（各自 MAX_CONCURRENCY 上限）；跨组合
      另有 worker 的全局最小调用间隔节流兜底，上游配额不会被 N 个组合打穿。
    - bus.beat / reap_stale_turns 是全库共享的：多个 Supervisor 重复跳/扫是幂等的
      （先到者收走，后到者零收），不值得为省这点重复做协调。
    """

    def __init__(self) -> None:
        self.sups: dict[str, Supervisor] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self.stop = threading.Event()

    async def sync(self) -> None:
        """对齐组合表 → Supervisor 任务集合。增删都在这里，任务只增不抢。"""
        names = set(await asyncio.to_thread(groups.list_names))
        for gone in sorted(set(self.sups) - names):
            self.sups.pop(gone).shutdown()               # 非阻塞（_kill_pid 发射后不等待）
            t = self.tasks.pop(gone, None)
            if t and not t.done():
                t.cancel()                               # 立刻捅破 run-loop 的睡眠
            # 被删组合的轮次任务**绝不取消**（拍板项，不许「顺手改进」）：它们不是 run-loop
            # 任务的子任务（create_task 产生的是兄弟任务），请求停机杀树后各自走完整
            # _finish_failed，行终态 failed；对已删除组合的落库是按房间名的字符串键行，
            # 无害留存——与旧 daemon 线程不 join 的行为一致（反而收尾得更干净，没有取消打断）。
        for fresh in sorted(names - set(self.sups)):
            sup = Supervisor(room=fresh)
            self.sups[fresh] = sup
            self.tasks[fresh] = asyncio.create_task(sup.run(), name=f"turn-{fresh}")

    async def run(self, once: bool = False) -> None:
        # 空表兜底（老库升级/全新库）：先有入口组合，再对齐 Supervisor 集合
        await asyncio.to_thread(groups.ensure_default)
        await self.sync()
        if not once:
            while not self.stop.is_set():
                await self.sync()          # 组合页增删 → 1s 内起停对应 Supervisor
                await asyncio.sleep(1.0)
            return
        # once：各房间的收敛任务自己会退（Supervisor.run(once=True)），全退即收工
        while True:
            await self.sync()
            pending = [t for t in self.tasks.values() if not t.done()]
            if not pending:
                break
            await asyncio.wait(pending, timeout=0.5)     # 不传播异常（asyncio.wait 语义）

    def shutdown(self) -> None:
        self.stop.set()
        for sup in self.sups.values():
            sup.shutdown()
        self.sups.clear()
        self.tasks.clear()


def _parse_retry_after(err: str) -> float:
    m = re.search(r"retry in (\d+)\s*s", err or "", re.I)
    if m:
        return min(max(float(m.group(1)), 20), config.RETRY_COOLDOWN_CAP)
    return config.RETRY_COOLDOWN


def main(once: bool = False) -> int:
    """只跑调度器（网页请单独起：uv run loveless api）。"""
    config.ensure_dirs()

    async def _amain() -> None:
        fleet = Fleet()
        try:
            await fleet.run(once=once)
        finally:
            fleet.shutdown()     # 在 asyncio.run 的取消收尾里跑 → request_stop 杀孩子；
    try:                         # 顺带修掉旧版「崩溃路径不收尾」的漏：非 Ctrl+C 的崩也先杀树再抛
        asyncio.run(_amain())
    except KeyboardInterrupt:
        print("\n已停止调度器。")
    return 0
