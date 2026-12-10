"""员工的一轮：把新消息喂给现成的 claude CLI，回复发回群里。

关键设计：
- 员工不是常驻进程，而是「一次唤醒 = 一次 claude -p 调用」，用 --resume <session_id> 保持记忆。
  进程崩溃/重启都不丢上下文（会话存在 ~/.claude 里），天然支持 24/7。
- 失败绝不推进游标：消息仍是未读，下次唤醒会自动补上；429 之类瞬时错误按退避重试。
- 全局节流：上游网关容易限流，两次 CLI 调用之间保持最小间隔并串行取号。
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path

from .. import config
from ..services import masking, memory, profiles as settings, protocol, roles, room as bus
from .env import runtime_env

_throttle = threading.Lock()
_last_call = 0.0

# 停机位与在场子进程登记：request_stop 靠 _live 才收得掉在跑的 claude（见其 docstring）
_stop = threading.Event()
_live: set[subprocess.Popen] = set()
_live_lock = threading.Lock()


def stopping() -> bool:
    """进程正在退出：在场轮次会被收掉，不再起新调用、不再往群里广播。"""
    return _stop.is_set()


def kill_tree(proc: subprocess.Popen) -> None:
    """连树带根杀：claude/vite 都会再拉孙进程，只 terminate 一层会留孤儿。

    Windows 的 TerminateProcess 只打一层，走 taskkill /T；其他平台退回 kill()。
    目标已死按成功算——退出路径上任何一步都不该被它绊倒。
    """
    try:
        if os.name == "nt" and proc.pid and proc.pid > 0:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=10)
        else:
            proc.kill()
    except (OSError, subprocess.SubprocessError):
        pass


def request_stop() -> None:
    """退出流程第一步：置停机位，并一枪收掉所有在场的 claude 子进程。

    不杀的话线程池的非 daemon 线程会把解释器退出卡在 communicate 上
    （单轮上限 30 分钟），表现为 Ctrl+C 之后永远停在「正在停止」。
    杀完后轮次按失败收尾、游标不动，重启自动补跑，消息不丢。
    """
    _stop.set()
    with _live_lock:
        procs = [*_live]
    for p in procs:
        kill_tree(p)


def _run_claude(args: list[str], *, prompt: str, env: dict[str, str],
                timeout: float) -> subprocess.CompletedProcess:
    """subprocess.run 的可停版：Popen 登记在 _live 里，request_stop 才收得掉。

    超时语义与 subprocess.run 一致：杀进程、收完输出、抛 TimeoutExpired。
    """
    proc = subprocess.Popen(
        args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
        cwd=str(config.WORK_DIR), env=env,
    )
    with _live_lock:
        _live.add(proc)
    if _stop.is_set():
        # 停机令在「预检之后、登记之前」落下的漏网窗口：当场补枪，不留孤儿。
        # 杀完 communicate 立刻返回，按失败收尾（停机路上不广播）。
        kill_tree(proc)
    try:
        out, errp = proc.communicate(input=prompt, timeout=timeout)
        return subprocess.CompletedProcess(args, proc.returncode, out, errp)
    except subprocess.TimeoutExpired:
        kill_tree(proc)
        proc.communicate()
        raise
    finally:
        with _live_lock:
            _live.discard(proc)


def _wait_slot() -> None:
    """全局最小间隔，避免同一瞬间多个员工一起打爆上游配额（停机时立即让路）。"""
    global _last_call
    while not _stop.is_set():
        with _throttle:
            wait = config.MIN_CALL_INTERVAL - (time.time() - _last_call)
            if wait <= 0:
                _last_call = time.time()
                return
        time.sleep(min(wait, 1.0))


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


def _last_result_json(raw: str) -> dict | None:
    """-p --output-format json 一般只有一个 JSON 对象；也兼容 stream-json 多行。"""
    for line in reversed(raw.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            j = json.loads(line)
        except json.JSONDecodeError:
            continue
        if j.get("type") == "result":
            return j
    try:
        j = json.loads(raw)
        return j if j.get("type") == "result" else None
    except (json.JSONDecodeError, ValueError):
        return None


def _retryable(data: dict | None, raw: str, proc: subprocess.CompletedProcess) -> bool:
    blob = (raw or "") + (proc.stderr or "")
    if any(k in blob for k in ("429", "rate limit", "overloaded", "529", "503", "timed out",
                               "connection", "ECONNRESET")):
        return True
    if data is None:
        return proc.returncode != 0
    if data.get("api_error_status") in (429, 500, 502, 503, 529):
        return True
    return bool(data.get("is_error")) and not data.get("result")


def _build_args(role: roles.Role, llm: "settings.EffectiveLLM",
                roster: list[str], sid_saved: str) -> list[str]:
    """拼 claude 命令行。llm 是 settings.effective_llm 解析出的生效配置：
    effort 保证非空；model 可为空 = 不注入 --model，由 claude 自己已有的配置决定上游。
    """
    args = [
        config.CLAUDE_BIN, "-p",
        "--output-format", "json",
        "--permission-mode", role.permission_mode,
        "--add-dir", str(config.WORK_DIR),
    ]
    if llm.model:
        args += ["--model", llm.model]
    if role.max_turns > 0:
        args += ["--max-turns", str(role.max_turns)]
    if llm.effort:
        args += ["--effort", llm.effort]
    if role.allowed_tools:
        args += ["--allowed-tools", ",".join(role.allowed_tools)]
    if role.mcp_config:
        p = config.ROOT / role.mcp_config
        if p.is_file():
            args += ["--mcp-config", str(p), "--strict-mcp-config"]
    for d in role.plugin_dirs:
        pp = config.ROOT / d
        if pp.is_dir():
            args += ["--plugin-dir", str(pp)]
    if sid_saved:
        args += ["--resume", sid_saved]
    args += ["--append-system-prompt", system_prompt(role, roster)]
    return args


def _finish_failed(turn_id: str, room: str, who: str, state: str, err: str, *,
                   note: str, session_id: str = "", cost: float = 0.0) -> dict:
    """失败统一收尾：轮次落库 + 群里报 error。游标不推进，消息保持未读，下次唤醒自动补投。

    停机路上只落库、不广播：群聊马上随进程一起没了，报错只会是退出时的噪音。
    """
    bus.turn_end(turn_id, state, session_id=session_id, cost=cost, error=err)
    if not _stop.is_set():
        bus.post(room, config.SYSTEM_SENDER, f"{who} {note}", "error",
                 {"turn_id": turn_id, "chain": 0})
    return {"state": state, "reply": "", "mentions": [], "cost_usd": 0.0, "error": err}


def save_memories(role: roles.Role, reply: str, turn_id: str) -> int:
    """把回复里的 🧠 标记落进长期记忆，返回落库条数（同内容会被去重成一条）。

    单独成函数是为了能被自检直接驱动——run_turn 要起 claude 子进程，测不到这一段。
    """
    if not roles.remembers(role):
        return 0
    return sum(1 for item in memory.extract_from_reply(reply)
               if memory.append(role.name, item, source=f"turn:{turn_id}"))


def run_turn(role: roles.Role, room: str, roster: list[str], trigger: str,
             chain: int = 0) -> dict:
    """执行一轮。返回 {state, reply, mentions, cost_usd, session_id, error}。"""
    new = [m for m in bus.since(room, bus.get_cursor(room, role.name)) if m.sender != role.name]
    if not new:
        tail = bus.last_id(room) or ""
        if tail:
            bus.set_cursor(room, role.name, tail)
        return {"state": "idle", "reply": "", "mentions": [], "cost_usd": 0.0}

    last_seen = new[-1].id
    prompt = build_prompt(room, new)
    sid_saved = _load_sid(room, role.name)
    # 生效配置在这里解析一次（角色 → 系统 → 兜底），整轮只用这一份，别中途各拼各的
    llm = settings.effective_llm(role)
    # 失败文本的脱敏名单必须含**生效**的那两把：角色留空时密钥来自系统级（只存在库里），
    # ambient_secrets 看不见它——漏了就会随失败播报原文泄进无鉴权群聊与 turns.error。
    eff_secrets = [s for s in (llm.auth_token, llm.api_key) if s]

    def mask_err(text: str) -> str:
        return masking.mask_secrets(text, [*masking.secret_values(role), *eff_secrets,
                                          *masking.ambient_secrets()])
    args = _build_args(role, llm, roster, sid_saved)

    turn_id = bus.turn_start(room, role.name, trigger)
    # 网关/密钥按生效配置注入：角色自己没配就注入系统级的（若有）；两级都空则原样
    # 透传进程环境，由 claude 自己决定上游
    env = runtime_env(role.model_copy(update={
        "base_url": llm.base_url, "auth_token": llm.auth_token, "api_key": llm.api_key}))

    err = ""
    data = None
    for attempt in range(1, config.RETRIES + 1):
        if _stop.is_set():                     # 退出路上不再起任何新调用
            err = "进程退出，轮次中止"
            break
        _wait_slot()
        if _stop.is_set():
            # 二次检查：预检时还没停机、睡在节流里的这几秒里停机令落下了。
            # 漏了这条就是「已全部停止但进程不退」——spawn 出的新 claude 没人收。
            err = "进程退出，轮次中止"
            break
        try:
            proc = _run_claude(args, prompt=prompt, env=env, timeout=config.TURN_TIMEOUT)
        except subprocess.TimeoutExpired:
            err = f"第 {attempt} 次：超过 {config.TURN_TIMEOUT:.0f}s 未返回"
            if attempt < config.RETRIES and not _stop.is_set():
                if _stop.wait(config.RETRY_BASE * attempt):   # 退避中途停机：睡不满就收
                    break
                continue
            return _finish_failed(turn_id, room, role.name, "timeout", err,
                                  note=f"本轮超时（{err}），消息未丢，下次唤醒会重试。")
        except FileNotFoundError:
            err = "claude 可执行文件未找到，请确认已安装并加入 PATH"
            return _finish_failed(turn_id, room, role.name, "failed", err,
                                  note=f"无法启动：{err}")

        raw = (proc.stdout or "").strip()
        with (config.LOG_DIR / f"{role.name}.log").open("a", encoding="utf-8") as f:
            f.write(f"\n===== {bus.now_iso()} turn={turn_id} try={attempt} rc={proc.returncode} =====\n")
            f.write(raw[-20000:])
            if proc.stderr:
                f.write("\n--stderr--\n" + proc.stderr[-8000:])

        data = _last_result_json(raw)
        # 失败文本会进群聊 / turns.error / queue_state，那些口子都没鉴权：在源头脱敏，
        # 别指望每个出口都记得过滤（claude 的报错常把整个网关 URL 或环境变量回显出来）。
        if data is None:
            err = mask_err(f"第 {attempt} 次：无法解析 CLI 输出 (rc={proc.returncode}): "
                           f"{raw[-300:] or (proc.stderr or '')[-300:]}")
        elif data.get("is_error"):
            err = mask_err(f"第 {attempt} 次：{(data.get('result') or '').strip()[:300] or 'is_error'}")
        else:
            err = ""

        if not err and data is not None:
            break                                   # 成功
        if (attempt < config.RETRIES and not _stop.is_set()
                and _retryable(data, raw, proc)):
            delay = config.RETRY_BASE * attempt
            bus.turn_note(turn_id, f"重试 {attempt}/{config.RETRIES - 1}：{err[:120]}")
            if _stop.wait(delay):                   # 停机即醒，不再起下一次
                break
            continue
        break

    if data is None or err:
        # 失败：游标不动，消息保持未读，下次唤醒自动补投
        return _finish_failed(turn_id, room, role.name, "failed", err,
                              note=f"本轮失败：{err}", session_id=sid_saved,
                              cost=float((data or {}).get("total_cost_usd") or 0))

    sid = data.get("session_id") or sid_saved
    if sid:
        _session_file(room, role.name).write_text(sid, encoding="utf-8")
    reply = (data.get("result") or "").strip()
    cost = float(data.get("total_cost_usd") or 0)
    bus.set_cursor(room, role.name, last_seen)
    mentions = protocol.mentions_of_reply(reply, roster, role.name)
    bus.turn_end(turn_id, "done", session_id=sid, cost=cost)

    noop = reply.upper().strip(". ") == "NOOP"
    if reply and not noop:
        bus.post(room, role.name, reply, "msg",
                 {"turn_id": turn_id, "cost_usd": cost, "mentions": mentions,
                  "chain": chain, "model": llm.model})
        # 自动提取并保存记忆
        save_memories(role, reply, turn_id)
    return {"state": "done", "reply": reply, "mentions": mentions, "cost_usd": cost,
            "session_id": sid, "noop": noop}
