"""员工的一轮：把新消息喂给 claude CLI（经 claude-agent-sdk 的 query()），回复发回群里。

关键设计：
- 员工不是常驻进程，而是「一次唤醒 = 一次 claude 调用」，用 --resume <session_id> 保持记忆。
  进程崩溃/重启都不丢上下文（会话存在 ~/.claude 里），天然支持 24/7。
- 失败绝不推进游标：消息仍是未读，下次唤醒会自动补上；429 之类瞬时错误按退避重试。
- 全局节流：上游网关容易限流，两次调用之间保持最小间隔并串行取号。
- 取消不杀进程；登记表才是唯一的枪。裸 asyncio 取消打进 SDK 的 close() 会在它的下一个
  await 处穿透（close 的 anyio shield 只挡 anyio 起源的取消），SDK 自己的 terminate/kill
  升级也只是单层——所以超时、停机、删组合全部走 _live 里的 pid + taskkill /F /T。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from contextlib import aclosing, suppress
from dataclasses import dataclass
from pathlib import Path

from claude_agent_sdk import (CLIConnectionError, CLINotFoundError,
                              CLIJSONDecodeError, ClaudeAgentOptions, ProcessError,
                              ResultError, query)
# MessageParseError 不在 0.2.191 的顶层出口里，从 _errors 取（版本脆弱，挪走会当场 ImportError）。
from claude_agent_sdk._errors import MessageParseError
# 私有路径，版本脆弱：0.2.191 里 SubprocessCLITransport 不在顶层 __all__（verified）。
# 挪走会在启动时当场 ImportError——宁可大声炸也别静默丢掉补枪能力。
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
from claude_agent_sdk.types import AssistantMessage, ResultMessage, SystemMessage

from .. import config
from ..services import masking, memory, profiles as settings, protocol, roles, room as bus
from .env import runtime_env

_last_call = 0.0                             # 全局节流时间戳：取号在调用 START 时打点

# 停机位与在场子进程登记：request_stop 靠 _live 里的 pid 才收得掉在跑的 claude（见其 docstring）
_stop = threading.Event()
_live: set["_LiveCall"] = set()
_live_lock = threading.Lock()


class _LiveCall:
    """在场调用的登记项：pid 是 connect 后立刻快照的一次性 int。

    绝不在杀进程时才去读 transport._process——close() 会把它置 None（wheel 里验证过：
    subprocess_cli.py close 的收尾），恰恰在最需要 pid 的时刻读不到。"""
    __slots__ = ("pid",)

    def __init__(self, pid: int) -> None:
        self.pid = pid


@dataclass
class CompletedTurn:
    """_run_claude 的归一化结果（旧 subprocess.CompletedProcess 的替身）。"""
    stdout: str = ""        # stdout 等价物：每条收到的消息一行 replay
    stderr: str = ""        # SDK 的 stderr 转接头（_run_claude 收尾时聚合；桩路径为空）
    returncode: int = 0     # 0 干净；CLI 非 0 退出码；spawn/停机中止给 1；超时直接抛
    data: dict | None = None  # 最后一条 ResultMessage 归一成旧 result-JSON 形状；没有则 None


def stopping() -> bool:
    """进程正在退出：在场轮次会被收掉，不再起新调用、不再往群里广播。"""
    return _stop.is_set()


def kill_tree(proc: subprocess.Popen) -> None:
    """连树带根杀：claude/vite 都会再拉孙进程，只 terminate 一层会留孤儿。

    Windows 的 TerminateProcess 只打一层，走 taskkill /T；其他平台退回 kill()。
    目标已死按成功算——退出路径上任何一步都不该被它绊倒。
    只用于 cli.py 退出路径上的 vite/uvicorn 子进程树（阻塞是 parity）；
    在场 claude 的杀戮一律走 _kill_pid（非阻塞）。
    """
    try:
        if os.name == "nt" and proc.pid and proc.pid > 0:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=10)
        else:
            proc.kill()
    except (OSError, subprocess.SubprocessError):
        pass


def _kill_pid(pid: int | None) -> None:
    """连树带根杀（taskkill /F /T）。发射后不等待：taskkill 输出无人消费，目标已死按成功算。

    不阻塞调用线程——loop 上的超时路径与 request_stop 都直接用它。
    不确认死亡：§2.6 的三条实证流程（超时杀/Ctrl+C 杀/删组合杀）就是确认手段。
    """
    if not pid or pid <= 0:
        return
    try:
        if os.name == "nt":
            subprocess.Popen(["taskkill", "/F", "/T", "/PID", str(pid)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            os.kill(pid, signal.SIGKILL)          # POSIX 单层，与旧 kill_tree 的 proc.kill() 同限
    except (OSError, subprocess.SubprocessError):
        pass


def request_stop() -> None:
    """退出流程第一步：置停机位，并一枪收掉所有在场的 claude 子进程。

    不杀的话轮次任务会一直 await 在 SDK 的流上（单轮上限 30 分钟），表现为
    Ctrl+C 之后永远停在「正在停止」。杀完后轮次按失败收尾、游标不动，
    重启自动补跑，消息不丢。发射后不等待，可以从 loop 中途（删组合）直接调。
    """
    _stop.set()
    with _live_lock:
        calls = [*_live]
    for call in calls:
        _kill_pid(call.pid)


async def _run_claude(options: ClaudeAgentOptions, *, prompt: str,
                      timeout: float) -> CompletedTurn:
    """SDK query() 的一轮消费：起进程（eager）→ 快照 pid 登记 → 子任务消费 → kill-first 超时。

    传自建 SubprocessCLITransport + 原始 options 与 query(prompt, options) 等价，
    前提是本项目不用 can_use_tool/hooks/session_store；若未来启用，回退为
    query(prompt, options) 并改用其它方式拿 pid。
    """
    turn = CompletedTurn()
    tap: deque[str] = deque(maxlen=2000)
    options.stderr = tap.append               # SDK 只在注册了回调时才接管 CLI 的 stderr

    # 窗口一（起进程前）：停机令已落，永不 spawn
    if _stop.is_set():
        return CompletedTurn(stdout="", stderr="进程退出，轮次中止", returncode=1)

    # transport.connect() 幂等（_process 已在则直接返回），后面的 query() 不会二次起进程。
    # spawn 必须在这里 eager 发生：生成器路径会把 connect 拖到第一次 __anext__ 里，
    # 那样登记窗口就漏了。CLINotFoundError / CLIConnectionError 原样上抛——
    # run_turn 把它们按「旧 Popen 的 FileNotFoundError」收进不重试的钉死失败路。
    transport = SubprocessCLITransport(prompt=prompt, options=options)
    await transport.connect()

    pid = int(transport._process.pid)         # connect 后立刻快照；杀时 transport._process 可能已是 None
    call = _LiveCall(pid)
    with _live_lock:
        _live.add(call)

    # 窗口二（connect 与登记之间的漏网窗口）：当场补枪，不留孤儿。
    # 封窗论证：停机令落在 (a) connect 前 → 窗口一拦下，没 spawn；(b) connect 期间 →
    # 进程已起，窗口二拿真 pid 连树杀掉；(c) 窗口二之后 → pid 已在 _live，request_stop 收得到。
    # 窗口二检查到消费子任务创建之间没有 await（单 loop 协作式调度），不存在第四个窗口。
    if _stop.is_set():
        _kill_pid(pid)
        with suppress(Exception):
            await transport.close()           # 生成器没启动过：这里是有界且幂等的显式 close
        return CompletedTurn(stderr="进程退出，轮次中止", returncode=1)

    task = asyncio.create_task(_consume(transport, prompt, options, turn, tap),
                               name="claude-turn")
    try:
        # 绝不用 asyncio.timeout / wait_for 包流本身：裸 asyncio 取消会在 SDK close() 的
        # 下一个 await 处穿透（其 shield 只挡 anyio 起源的取消），树就没机会被我们杀——
        # 超时必须先杀树、再取消。
        done, pending = await asyncio.wait({task}, timeout=timeout)
        if pending:                           # 超时：树先死，transport 还开着
            _kill_pid(pid)                    # taskkill /F /T——整棵树当场倒下
            task.cancel()                     # 再取消；对已死进程的 close() 是毫秒级
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(task, 10)
            turn.returncode = turn.returncode or 1
            turn.stderr = "\n".join(tap)
            # 超时打点可能滞后 TURN_TIMEOUT 到期一点点：补枪发射 + 对垂死进程的 close()
            # 清理（通常毫秒级，最坏被 close 内部升级拖到 ~20s 有界）。
            raise TimeoutError                # run_turn 统一排版「第 N 次：超过 Xs 未返回」
        exc = task.exception()
        if exc is not None:
            raise exc                         # 意料之外的 bug → _run_one 的脱敏兜底
        turn.stderr = "\n".join(tap)
        return turn
    finally:
        with _live_lock:
            _live.discard(call)


async def _consume(transport: SubprocessCLITransport, prompt: str,
                   options: ClaudeAgentOptions, turn: CompletedTurn,
                   tap: "deque[str]") -> None:
    """query() 的一次消费：replay 行 + 最后一条 ResultMessage 落袋；关闭链交给 SDK 自己。

    aclosing 是必须的：async for 在循环体抛异常时不会 close 迭代器（PEP 533 被推迟，
    SDK 的 client.py 自己也是显式 aclose）——生成器 unwind 会走 SDK 的关闭链
    （client finally → query.close() → transport.close()，最坏 ~20s 有界），然后异常
    才落到下面的 except。没有 transport.disconnect() 这个方法；消费路径上也不显式
    close()（并发的第二次 close 是竞态）。错误相位的区分：connect 阶段的
    CLIConnectionError = spawn 失败（上抛给 run_turn 的不重试路）；消费阶段的
    CLIConnectionError = 起了就死 ≈ 旧 rc≠0 + 空 stdout，走解析失败 + 重试梯子。
    """
    try:
        async with aclosing(query(prompt=prompt, options=options,
                                  transport=transport)) as stream:
            async for msg in stream:          # replay 行 + 最后一条 result 落袋
                if isinstance(msg, ResultMessage):
                    turn.data = _result_payload(msg)
                    turn.stdout += json.dumps(turn.data, ensure_ascii=False) + "\n"
                elif isinstance(msg, AssistantMessage):
                    turn.stdout += "".join(getattr(b, "text", "")
                                           for b in (msg.content or []))[:4000] + "\n"
                elif isinstance(msg, SystemMessage):
                    turn.stdout += f"[system] {getattr(msg, 'subtype', '')}\n"
                else:
                    turn.stdout += f"[{type(msg).__name__}]\n"
    except ResultError as e:                  # 错误 result 已随流吐过一帧
        if turn.data is None and getattr(e, "data", None):
            turn.data = _result_payload_from_raw(e.data)   # ResultError 带着原始 dict
        turn.returncode = e.exit_code if e.exit_code is not None else 1
        tap.append(f"process-error: {e}")
    except ProcessError as e:                 # 非 0 退出且无错误 result：data 保留——
        turn.returncode = e.exit_code if e.exit_code is not None else 1   # rc≠0 + 可解析非错误 = 成功（parity）
        tap.append(f"process-error: {e}")
    except (CLIJSONDecodeError, MessageParseError) as e:
        # SDKJSONDecodeError 就是 CLIJSONDecodeError 的别名；流线损坏/超过 buffer 上限
        # → 解析失败形状，走旧「解析不出 CLI 输出」的重试梯子
        turn.data = None
        turn.returncode = 1
        tap.append(f"process-error: {e}")
    except CLIConnectionError as e:           # spawn 后立刻死（write/first-read 阶段）
        turn.returncode = 1                   # ≈ 旧 rc≠0 + 空 stdout
        tap.append(f"process-error: {e}")
    except Exception as e:                    # SDK 内部异常（如 initialize 控制请求超时）：
        turn.data = None                      # 旧世界分类不了的一律按「解析不出」走重试梯子，
        turn.returncode = 1                   # 轮次行正常收尾，绝不卡成 running 孤儿
        tap.append(f"process-error: {e}")


def _result_payload(msg: ResultMessage) -> dict:
    """ResultMessage → 旧 `-p --output-format json` 的 result 帧形状（键名逐字对齐，
    保住 _retryable 与 run_turn 分类对旧载荷键的依赖）。"""
    return {"type": "result", "subtype": msg.subtype, "result": msg.result,
            "session_id": msg.session_id, "total_cost_usd": msg.total_cost_usd,
            "is_error": bool(msg.is_error), "api_error_status": msg.api_error_status,
            "num_turns": msg.num_turns, "errors": list(msg.errors or [])}


def _result_payload_from_raw(raw: dict) -> dict:
    """ResultError.data 里的 result 帧本来就是 CLI 原始 JSON（旧载荷形状），原样收下。"""
    out = dict(raw)
    out.setdefault("type", "result")
    return out


async def _wait_slot() -> None:
    """全局最小间隔，避免同一瞬间多个员工一起打爆上游配额（停机时立即让路）。

    取号打点在调用 START 时（parity，不是完成之后——围着整轮转的信号量会变成
    「完成后 12s 一轮」）。不需要锁：检查-打点的临界区里没有 await，所有调用者
    都在同一个 loop 线程上（协作式调度），跨线程的 request_stop 从不碰 _last_call。
    """
    global _last_call
    while not _stop.is_set():
        wait = config.MIN_CALL_INTERVAL - (time.time() - _last_call)
        if wait <= 0:
            _last_call = time.time()
            return
        await asyncio.sleep(min(wait, 1.0))   # 停机即醒；从停机让路时不消费号位


async def _stop_sleep(seconds: float) -> bool:
    """停机可中断的退避：睡满返回 False；中途停机令落地返回 True（睡不满就收）。"""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if _stop.is_set():
            return True
        await asyncio.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
    return _stop.is_set()


def build_prompt(room: str, new_msgs: list[bus.Message]) -> str:
    lines = [f"[群聊 {room}] 自你上次发言后的新消息："]
    lines += [f"- {m.sender}：{m.body}" for m in new_msgs]
    lines.append("")
    lines.append("请按协议回复（需要时用 @角色名 交接；无话可说回 NOOP）。")
    return "\n".join(lines)


def system_prompt(role: roles.Role, roster: list[str], room: str | None = None) -> str:
    """追加在角色系统提示词后面的群聊协议。room = 本轮所在房间（组合名）：
    一个角色可以同时进多个组合，协议里报的房间名必须是**这一轮**的那个。"""
    parts = [role.prompt.rstrip()]
    if role.goal:
        parts.append(f"\n\n## 你的目标\n{role.goal}")
    if role.backstory:
        parts.append(f"\n\n## 你的背景\n{role.backstory}")
    # 注入长期记忆
    if roles.remembers(role):
        mem_block = memory.format_for_prompt(role.name)
        if mem_block:
            parts.append(f"\n\n{mem_block}")
    parts.append("\n\n" + protocol.PROTOCOL.format(room=room or config.ROOM,
                                    roster=", ".join(roster),
                                    workdir=str(config.WORK_DIR),
                                    sender=config.HUMAN_SENDER))
    return "".join(parts)


def _session_file(room: str, role_name: str) -> Path:
    """claude 会话 id 存放处，按 (房间, 角色) 一份——同一角色进多个组合时，
    两个房间的对话上下文必须各聊各的，共用一个 session 会把 A 组的话漏进 B 组。
    老库升级的兼容：分房文件还没落出来之前，回退读旧的单文件 session_<角色>.txt
    （只读不改名）——默认房间续上旧上下文，新房间从零开始，成功一轮后自然分家。"""
    return config.DATA_DIR / f"session_{room}_{role_name}.txt"


def _load_sid(room: str, role_name: str) -> str:
    f = _session_file(room, role_name)
    if f.is_file():
        return f.read_text(encoding="utf-8").strip()
    legacy = config.DATA_DIR / f"session_{role_name}.txt"       # 单房间时代的旧文件
    return legacy.read_text(encoding="utf-8").strip() if legacy.is_file() else ""


def _retryable(data: dict | None, raw: str, proc: CompletedTurn) -> bool:
    blob = (raw or "") + (proc.stderr or "")
    if any(k in blob for k in ("429", "rate limit", "overloaded", "529", "503", "timed out",
                               "connection", "ECONNRESET")):
        return True
    if data is None:
        return proc.returncode != 0
    if data.get("api_error_status") in (429, 500, 502, 503, 529):
        return True
    return bool(data.get("is_error")) and not data.get("result")


def _resolve_cli_path() -> str | None:
    """解析 CLAUDE_BIN 成绝对路径；解析不了返回 None（调用方按「未找到」钉死失败收场）。

    - 已是存在的文件路径 → 绝对化
    - 裸名字 → shutil.which
    - 解析结果是 .bat/.cmd → None：SDK 拒绝批处理壳（CreateProcess 会把它改写成
      cmd.exe /c，参数注入不可防），Popen 时代靠文件关联能跑；这里提前退回，
      让失败落在钉死的中文提示上，而不是 SDK 的英文异常
    - 返回 None 的另一个后果是 SDK 会在 cli_path 缺省时**优先**用 wheel 自带的
      _bundled/claude.exe——静默换 CLI 不是我们要的行为，所以永远传绝对路径
    """
    configured = config.CLAUDE_BIN
    if os.path.isfile(configured):
        resolved = Path(configured).resolve()
    else:
        found = shutil.which(configured)
        if found is None:
            return None
        resolved = Path(found)
    if resolved.suffix.lower() in (".bat", ".cmd"):
        return None
    return str(resolved)


def _build_options(role: roles.Role, llm: "settings.EffectiveLLM",
                   roster: list[str], sid_saved: str,
                   env_overrides: dict[str, str], cli_path: str) -> ClaudeAgentOptions:
    """把旧 `claude -p …` 的旗子逐一映射进 ClaudeAgentOptions（对照 0.2.191 的
    _build_command 逐条验证过）。cli_path 必须是已解析的绝对路径——调用方绝不传 None，
    否则 SDK 会静默换成 wheel 自带的 CLI。"""
    assert cli_path is not None
    opts = ClaudeAgentOptions(
        permission_mode=role.permission_mode,
        add_dirs=[str(config.WORK_DIR)],
        model=llm.model or None,               # 非空才注入 --model（None = 省略旗子）
        max_turns=role.max_turns if role.max_turns > 0 else None,
        effort=llm.effort or None,
        allowed_tools=list(role.allowed_tools) if role.allowed_tools else [],
        resume=sid_saved or None,
        # 必须用 preset+append 形态：裸 str 会**替换**掉 CLI 的系统提示词。
        # 协议块报的是 config.ROOM（不是本轮房间）——与旧 _build_args(role, roster)
        # 的调用一字不差，是登记在案的潜伏怪癖，不许「顺手修掉」。
        system_prompt={"type": "preset", "preset": "claude_code",
                       "append": system_prompt(role, roster)},
        cwd=str(config.WORK_DIR),
        env=dict(env_overrides),               # 空 dict = 纯透传 → 留空=透传 CLI 登录态
        cli_path=cli_path,
        # SDK 默认把单条 stream-json 行卡在 1MB（超了抛 CLIJSONDecodeError）；
        # 旧 Popen 不设上限，64MB 恢复旧行为，CLIJSONDecodeError 的兜底仍是残网。
        max_buffer_size=64 * 1024 * 1024,
    )
    if role.mcp_config:
        p = config.ROOT / role.mcp_config
        if p.is_file():
            opts.mcp_servers = str(p)
            opts.strict_mcp_config = True
    plugins = [{"type": "local", "path": str(config.ROOT / d)}
               for d in role.plugin_dirs if (config.ROOT / d).is_dir()]
    if plugins:
        opts.plugins = plugins
    return opts


async def _finish_failed(turn_id: str, room: str, who: str, state: str, err: str, *,
                         note: str, session_id: str = "", cost: float = 0.0) -> dict:
    """失败统一收尾：轮次落库 + 群里报 error。游标不推进，消息保持未读，下次唤醒自动补投。

    停机路上只落库、不广播：群聊马上随进程一起没了，报错只会是退出时的噪音。
    """
    await asyncio.to_thread(bus.turn_end, turn_id, state, session_id=session_id,
                            cost=cost, error=err)
    if not _stop.is_set():
        await asyncio.to_thread(bus.post, room, config.SYSTEM_SENDER, f"{who} {note}", "error",
                                {"turn_id": turn_id, "chain": 0})
    return {"state": state, "reply": "", "mentions": [], "cost_usd": 0.0, "error": err}


def save_memories(role: roles.Role, reply: str, turn_id: str) -> int:
    """把回复里的 🧠 标记落进长期记忆，返回落库条数（同内容会被去重成一条）。

    单独成函数是为了能被自检直接驱动——run_turn 要起 claude 子进程，测不到这一段。
    保持 sync：run_turn 经 asyncio.to_thread 调它。
    """
    if not roles.remembers(role):
        return 0
    return sum(1 for item in memory.extract_from_reply(reply)
               if memory.append(role.name, item, source=f"turn:{turn_id}"))


async def run_turn(role: roles.Role, room: str, roster: list[str], trigger: str,
                   chain: int = 0) -> dict:
    """执行一轮。返回 {state, reply, mentions, cost_usd, session_id, error}。

    所有 bus/文件调用都经 asyncio.to_thread 下放线程；唯一的 sync 例外是
    CancelledError 收尾（asyncio.run 取消收尾时 loop 正在死亡，毫秒级 SQLite 写）。
    """
    cur = await asyncio.to_thread(bus.get_cursor, room, role.name)
    new = [m for m in await asyncio.to_thread(bus.since, room, cur) if m.sender != role.name]
    if not new:
        # 空转路径的游标推进必须带守卫：无条件 set_cursor 会给从未上岗的角色造出
        # cursor 行，/api/roles 的「上岗过」语义（get_cursor is not None）就翻了
        tail = await asyncio.to_thread(bus.last_id, room) or ""
        if tail:
            await asyncio.to_thread(bus.set_cursor, room, role.name, tail)
        return {"state": "idle", "reply": "", "mentions": [], "cost_usd": 0.0}

    last_seen = new[-1].id
    prompt = build_prompt(room, new)          # 纯函数，loop 上直接拼
    # 生效配置在这里解析一次（角色 → 系统 → 兜底），整轮只用这一份，别中途各拼各的
    sid_saved = await asyncio.to_thread(_load_sid, room, role.name)
    llm = await asyncio.to_thread(settings.effective_llm, role)
    # 失败文本的脱敏名单必须含**生效**的那两把：角色留空时密钥来自系统级（只存在库里），
    # ambient_secrets 看不见它——漏了就会随失败播报原文泄进无鉴权群聊与 turns.error。
    eff_secrets = [s for s in (llm.auth_token, llm.api_key) if s]

    def mask_err(text: str) -> str:
        return masking.mask_secrets(text, [*masking.secret_values(role), *eff_secrets,
                                          *masking.ambient_secrets()])

    # 网关/密钥按生效配置注入：base={} 时 runtime_env 返回**恰好**那几把非空 ANTHROPIC_*；
    # 两级都空则 env 留空 dict = 纯透传，由 claude 自己决定上游（runtime_env 本体不动）
    env_overrides = runtime_env(role.model_copy(update={
        "base_url": llm.base_url, "auth_token": llm.auth_token, "api_key": llm.api_key}),
        base={})
    cli = await asyncio.to_thread(_resolve_cli_path)
    options = None
    if cli is not None:                       # 绝不拿 None 的 cli_path 建 options——
        options = await asyncio.to_thread(    # 那会让 SDK 静默换 wheel 自带的 CLI。
            _build_options, role, llm, roster, sid_saved, env_overrides, cli)
    # 解析放在 turn_start 之前：旧行为里 args 也是在轮次行落库前拼好的

    turn_id = await asyncio.to_thread(bus.turn_start, room, role.name, trigger)

    err = ""
    data = None
    finalized = False                         # 任何终局 turn_end 落定后置真：取消不许覆盖终局
    try:
        if options is None:
            err = "claude 可执行文件未找到，请确认已安装并加入 PATH"
            res = await _finish_failed(turn_id, room, role.name, "failed", err,
                                       note=f"无法启动：{err}")
            finalized = True
            return res

        for attempt in range(1, config.RETRIES + 1):
            if _stop.is_set():                # 退出路上不再起任何新调用
                err = "进程退出，轮次中止"
                break
            await _wait_slot()
            if _stop.is_set():
                # 二次检查：预检时还没停机、睡在节流里的这几秒里停机令落下了。
                # 漏了这条就是「已全部停止但进程不退」——spawn 出的新 claude 没人收。
                err = "进程退出，轮次中止"
                break
            try:
                turn = await _run_claude(options, prompt=prompt, timeout=config.TURN_TIMEOUT)
            except TimeoutError:
                err = f"第 {attempt} 次：超过 {config.TURN_TIMEOUT:.0f}s 未返回"
                if attempt < config.RETRIES and not _stop.is_set():
                    if await _stop_sleep(config.RETRY_BASE * attempt):   # 退避中途停机：睡不满就收
                        break
                    continue
                # 退避中停机落下来会走 break → 下面统一的 failed 收尾（旧行为的角落）
                res = await _finish_failed(turn_id, room, role.name, "timeout", err,
                                           note=f"本轮超时（{err}），消息未丢，下次唤醒会重试。")
                finalized = True
                return res
            except (CLINotFoundError, CLIConnectionError):
                # connect 阶段的 spawn 失败 ≈ 旧 Popen 的 FileNotFoundError：
                # 不重试的钉死失败路（比旧的裸 OSError 更体面，文案逐字一致）
                err = "claude 可执行文件未找到，请确认已安装并加入 PATH"
                res = await _finish_failed(turn_id, room, role.name, "failed", err,
                                           note=f"无法启动：{err}")
                finalized = True
                return res

            raw = (turn.stdout or "").strip()
            log_path = config.LOG_DIR / f"{role.name}.log"
            header = (f"\n===== {bus.now_iso()} turn={turn_id} try={attempt} "
                      f"rc={turn.returncode} =====\n")
            body = raw[-20000:]
            stderr_tail = ("\n--stderr--\n" + turn.stderr[-8000:]) if turn.stderr else ""

            def _append_log() -> None:
                # 失败原文**有意脱敏豁免**（parity）：日志文件不出网，原文要留给排障
                with log_path.open("a", encoding="utf-8") as f:
                    f.write(header)
                    f.write(body)
                    f.write(stderr_tail)

            await asyncio.to_thread(_append_log)

            data = turn.data
            # 失败文本会进群聊 / turns.error / queue_state，那些口子都没鉴权：在源头脱敏，
            # 别指望每个出口都记得过滤（claude 的报错常把整个网关 URL 或环境变量回显出来）。
            if data is None:
                err = mask_err(f"第 {attempt} 次：无法解析 CLI 输出 (rc={turn.returncode}): "
                               f"{raw[-300:] or turn.stderr[-300:]}")
            elif data.get("is_error"):
                err = mask_err(f"第 {attempt} 次：{(data.get('result') or '').strip()[:300] or 'is_error'}")
            else:
                err = ""

            if not err and data is not None:
                break                                   # 成功
            # 重试性判定只扫「结果帧 + stderr」：replay 行里有助手正文，混进去会把
            # 正文里的"429"字样误判成限流（旧世界 stdout 只有结果帧，没有正文）
            scan_raw = raw if data is None else json.dumps(data, ensure_ascii=False)
            if (attempt < config.RETRIES and not _stop.is_set()
                    and _retryable(data, scan_raw, turn)):
                await asyncio.to_thread(bus.turn_note, turn_id,
                                        f"重试 {attempt}/{config.RETRIES - 1}：{err[:120]}")
                if await _stop_sleep(config.RETRY_BASE * attempt):   # 停机即醒，不再起下一次
                    break
                continue
            break

        if data is None or err:
            # 失败：游标不动，消息保持未读，下次唤醒自动补投
            res = await _finish_failed(turn_id, room, role.name, "failed", err,
                                       note=f"本轮失败：{err}", session_id=sid_saved,
                                       cost=float((data or {}).get("total_cost_usd") or 0))
            finalized = True
            return res

        sid = data.get("session_id") or sid_saved
        if sid:
            await asyncio.to_thread(_session_file(room, role.name).write_text,
                                    sid, encoding="utf-8")
        reply = (data.get("result") or "").strip()
        cost = float(data.get("total_cost_usd") or 0)
        await asyncio.to_thread(bus.set_cursor, room, role.name, last_seen)
        mentions = protocol.mentions_of_reply(reply, roster, role.name)
        # 旗在终局写库**之前**落定：取消若落在写前/写中，行留给 reap_stale_turns 兜底
        # （旧世界 set_cursor 与 turn_end 之间的崩溃窗口一模一样），绝不被误覆盖成 failed
        finalized = True
        await asyncio.to_thread(bus.turn_end, turn_id, "done", session_id=sid, cost=cost)

        noop = reply.upper().strip(". ") == "NOOP"
        if reply and not noop:
            await asyncio.to_thread(bus.post, room, role.name, reply, "msg",
                                    {"turn_id": turn_id, "cost_usd": cost, "mentions": mentions,
                                     "chain": chain, "model": llm.model})
            # 自动提取并保存记忆（先播报后记忆的顺序是可观察契约，保持原样）
            await asyncio.to_thread(save_memories, role, reply, turn_id)
        return {"state": "done", "reply": reply, "mentions": mentions, "cost_usd": cost,
                "session_id": sid, "noop": noop}
    except asyncio.CancelledError:
        # 取消收尾（旧世界 Ctrl+C 杀树后的 parity 落库）：轮次行 failed、成员态 retrying、
        # 游标不动、不广播。sync 写是**故意的**（本包唯一例外）：asyncio.run 取消收尾时
        # loop 正在死亡，再排 to_thread 没人接；SQLite 毫秒级写就是当年池线程干的事。
        # reap_stale_turns 是残网：这里万一漏收的「running」行由下次启动回收。
        if not finalized:
            with suppress(Exception):         # teardown-only；写库失败就交给 reap 兜底
                cost = float((data or {}).get("total_cost_usd") or 0)
                bus.turn_end(turn_id, "failed", session_id=sid_saved, cost=cost,
                             error="进程退出，轮次中止")
                bus.set_member_state(room, role.name, "retrying", "进程退出，轮次中止")
        raise
