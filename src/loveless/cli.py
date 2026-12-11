"""命令行入口（Click）：起调度器 / 起 API / 发言 / 管角色。

统一用 uv 启动，不用直接调 python：

    uv run loveless up                     # 一条命令起全部（推荐）
    uv run loveless api                    # 只跑 FastAPI（前端连它）
    uv run loveless dev                    # 同时起 API + 前端 vite（带 --reload）
    uv run loveless start                  # 只跑调度器（群聊大脑）
    uv run loveless say "任务内容"          # 以管理员身份往群里发一条（--room 选组合）
    uv run loveless tail                   # 打印最近群聊（--room 选组合）
    uv run loveless roles / add / rm       # 角色包管理（存在 SQLite 的 roles 表里）
    uv run loveless groups / group-add / group-rm   # 组合管理（组合=房间+成员名单）
    uv run loveless probe dev              # 连通性测试：网关/密钥/模型能不能打通（一次 ping）
    uv run loveless roles-import/export    # yaml 只是备份格式（显式路径）

装好依赖后也可以直接 `.venv\\Scripts\\loveless.exe <子命令>`；
`uv run python -m loveless <子命令>` 同样有效（见 __main__.py）。

内部代号：后端包 loveless，前端工程 src/oldmoney。
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from shutil import which
from typing import Any, Callable

import click

from . import config
from .runtime import worker
from .services import groups, profiles as settings, protocol, roles, room as bus, seed

HELP_OPTION_NAMES = {"help_option_names": ["-h", "--help"]}

# uvicorn 入口：改包名只动这一处
APP_REF = "loveless.api:app"


def _node_paths() -> tuple[str | None, str | None]:
    """返回 (node 可执行文件路径, node_modules 里的 vite 入口)。

    不用 npm.cmd：Windows 下 CreateProcess 无法直接跑批处理（要 cmd /c 包装），
    直接拿 node.exe 跑 vite 的 bin 脚本最稳，也顺带绕开 npm 的包装层。
    """
    node = which("node") or which("node.exe")
    if not node:
        exe = "node.exe" if os.name == "nt" else "node"
        # LOVELESS_NODE_DIR 指本机 node 目录，别把开发者机器路径写进代码（.env 里配）
        for d in (config.NODE_DIR, os.path.expanduser("~/nodejs/bin"),
                  "/usr/local/bin"):
            if d and os.path.isfile(os.path.join(d, exe)):
                node = os.path.join(d, exe)
                break
    vite = None
    for cand in ("node_modules/vite/bin/vite.js",
                 "node_modules/.bin/vite", "node_modules/.bin/vite.js"):
        p = config.FRONTEND_DIR / Path(cand)
        if p.is_file():
            vite = str(p)
            break
    return node, vite


def _uv() -> str | None:
    """uv 可执行文件路径；找不到就返回 None（调用方退回 sys.executable -m）。"""
    return which("uv") or which("uv.exe")


def _uvicorn_cmd(host: str, port: int, reload: bool) -> list[str]:
    """起 uvicorn 的子进程命令：优先走 uv，退回到当前解释器。"""
    uv = _uv()
    if uv:
        # --no-sync：uv run 已经同步过依赖，子进程不必再各自 sync 一遍（会明显变慢）
        cmd = [uv, "run", "--no-sync", "uvicorn", APP_REF,
               "--host", host, "--port", str(port)]
    else:
        cmd = [sys.executable, "-m", "uvicorn", APP_REF,
               "--host", host, "--port", str(port)]
    if reload:
        cmd.append("--reload")
    return cmd


def _spawn(cmd: list[str], cwd: Path, log, env: dict[str, str] | None = None) -> subprocess.Popen:
    return subprocess.Popen(cmd, cwd=str(cwd), env=env or dict(os.environ),
                            stdout=log, stderr=subprocess.STDOUT)


def _start_vite(fe: Path, logs: Path, env: dict[str, str] | None = None) -> subprocess.Popen | None:
    """起前端 vite；缺 node 或依赖时只提示、不报错（返回 None）。"""
    node, vite_bin = _node_paths()
    if not node or not vite_bin:
        click.echo("· 找不到 node 或 src/oldmoney/node_modules（先 cd src/oldmoney && npm install），"
                   "跳过前端；后端照常运行")
        return None
    logs.mkdir(parents=True, exist_ok=True)
    vf = open(logs / "vite.log", "w", encoding="utf-8")
    try:
        return _spawn([node, vite_bin], fe, vf, env)
    except OSError as e:      # 起前端失败不该连带拖垮调度器与 API
        click.echo(f"· 前端启动失败：{e}；后端照常运行")
        return None


async def _wait_api_started(server: Any, *, died: Callable[[], bool], timeout_s: float = 10.0) -> bool:
    """盯 uvicorn serve 任务直到就绪；died()（serve 任务已死/超时）判 False。

    uvicorn 在 serve 协程里绑定失败会 sys.exit(STARTUP_FAILURE)——SystemExit 从任务里
    抛出会炸掉整个 asyncio.run，所以 _serve() 把它吞掉；任务正常结束且 started 恒 False，
    died() 为 True 就是「绑不上」。主循环不盯就会「全部就绪」地跑一个没有 API 的空壳
    （撞端口双开最常见）。
    """
    deadline = time.monotonic() + timeout_s
    while not server.started:
        if died() or time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.05)
    return True


@click.group(context_settings=HELP_OPTION_NAMES)
def cli() -> None:
    """loveless（内部代号）AI 员工群聊。

    \b
      uv run loveless up      一键起全部（调度器 + API + 前端）
      uv run loveless say     以管理员身份发一条群消息
      uv run loveless tail    看最近群聊
      uv run loveless roles   看库里的角色包，add/rm 改，probe 验网关
    """


@cli.command(context_settings=HELP_OPTION_NAMES)
@click.option("--no-front", "no_front", is_flag=True, help="不起前端，只跑调度器 + API")
def up(no_front: bool) -> None:
    """一键起全部：调度器 + FastAPI（同一进程）+ 前端 vite。Ctrl+C 全收。

    调度器和 API 合在一个进程、同一个事件循环里跑（uvicorn serve 与
    supervisor 舰队都是循环上的任务），共用同一份 SQLite，起停都省事。
    """
    config.ensure_dirs()
    try:
        asyncio.run(_up_amain(no_front))
    except KeyboardInterrupt:
        # 处理器安装前的早期窗口才会走到；「正在停止……」由 _up_amain 的 finally 打过
        pass


async def _up_amain(no_front: bool) -> None:
    import uvicorn
    from .runtime import supervisor

    fleet = supervisor.Fleet()
    server = uvicorn.Server(uvicorn.Config(APP_REF, host=config.HOST, port=config.PORT,
                                           log_level="warning"))
    procs: list[subprocess.Popen] = []
    vite: subprocess.Popen | None = None
    stop_evt = asyncio.Event()
    fail_fast = False                   # 绑不上端口的 fail-fast：teardown 不打「正在停止」（parity）
    prev_sigint = signal.getsignal(signal.SIGINT)
    loop = asyncio.get_running_loop()

    def _watch_failed(task: asyncio.Task) -> None:
        """调度器/API 任务挂了一行报错可诊断，不退出（与旧版线程死掉只报不退一致）。"""
        if task.cancelled():
            return                          # asyncio.run 收尾的取消不是故障，别当异常报
        exc = task.exception()
        if exc is not None and not isinstance(exc, SystemExit):
            click.echo(f"✗ {task.get_name()} 已退出：{type(exc).__name__}: {exc}", err=True)

    async def _serve() -> None:
        try:
            await server.serve()
        except SystemExit:
            pass                          # 绑定失败信号 = started False + 任务已结束；这里确定性吸收

    try:
        fleet_task = asyncio.create_task(fleet.run(), name="supervisor")
        fleet_task.add_done_callback(_watch_failed)
        click.echo("✓ 调度器已启动（每个组合一个调度任务，心跳/接力/补跑工作中）")
        api_task = asyncio.create_task(_serve(), name="api")
        api_task.add_done_callback(_watch_failed)
        # 绑定失败必须当场报错退出（fail-fast）：uvicorn 在 serve 协程里 sys.exit
        # 只死任务不杀进程，主循环不盯就是「全部就绪」的空壳（撞端口双开最常见）。
        if not await _wait_api_started(server, died=api_task.done, timeout_s=10.0):
            if not api_task.done():
                click.echo(f"✗ FastAPI 十秒未就绪（{config.HOST}:{config.PORT}），放弃启动", err=True)
            else:
                click.echo(f"✗ FastAPI 绑不上 {config.HOST}:{config.PORT}"
                           f"——多半已有一个 loveless 在跑：先停旧的，或换 LOVELESS_PORT 再起", err=True)
                with suppress(Exception):
                    api_task.exception()       # 确定性取回异常，别留给 GC 报
            fail_fast = True
            raise SystemExit(1)                # finally 收尾；exit code 1 走 main() 的 SystemExit 映射
        click.echo(f"✓ FastAPI: http://{config.HOST}:{config.PORT}  (接口文档 /api/docs)")
        # uvicorn 的 capture_signals 在 serve() 进入点同步装 SIGINT 处理（主线程）；
        # _wait_api_started 的轮询睡眠已让 serve() 跑过入口，此刻覆盖是确定性的。
        # 我们的处理器把 Ctrl+C 变成优雅收尾（uvicorn 自己的会等 SSE 流，永远等不到）。
        signal.signal(signal.SIGINT, lambda *_: loop.call_soon_threadsafe(stop_evt.set))
        fe = config.FRONTEND_DIR
        if fe.is_dir() and not no_front:
            vite = _start_vite(fe, config.LOG_DIR / "up")
            if vite:
                procs.append(vite)
                click.echo(f"✓ 前端启动中 → http://localhost:{config.FRONTEND_PORT}  (日志 .loveless/logs/up/vite.log)")
        else:
            click.echo("· 未起前端（src/oldmoney/ 缺失或 --no-front）；后端 API 仍可用")

        click.echo("\n全部就绪。Ctrl+C 退出（会一并收掉前端）。\n")
        while not stop_evt.is_set():
            if vite and vite.poll() is not None:
                click.echo("前端进程退出，详见 .loveless/logs/up/vite.log（后端与调度器继续运行）")
                procs.remove(vite)
                vite = None
            try:
                await asyncio.wait_for(stop_evt.wait(), timeout=2.0)
            except TimeoutError:
                pass
    finally:
        try:
            if not fail_fast:
                click.echo("\n正在停止……")
            # 停调度器 + 杀在场 claude 子进程 + 让排队轮次自动短路，全程不等待——
            # 在场轮次因子进程被杀瞬间收尾（消息未丢，重启自动补跑）。
            fleet.shutdown()
            server.should_exit = True          # 协作式 uvicorn 停机；不等待
            for p in procs:
                worker.kill_tree(p)            # vite 会拉 esbuild 孙进程，terminate 只杀一层
            click.echo("✓ 已全部停止")
        except KeyboardInterrupt:
            pass                               # 收尾中再按 Ctrl+C：不中断清场
        signal.signal(signal.SIGINT, prev_sigint)   # 最后一步才还原


@cli.command(context_settings=HELP_OPTION_NAMES)
@click.option("--once", is_flag=True, help="处理完队列即退出（测试用）")
def start(once: bool) -> None:
    """只启动调度器（群聊大脑，不提供服务）。"""
    from .runtime import supervisor

    raise SystemExit(supervisor.main(once=once))


@cli.command(context_settings=HELP_OPTION_NAMES)
@click.option("--host", default=config.HOST, show_default=True, help="监听地址")
@click.option("--port", type=int, default=config.PORT, show_default=True, help="监听端口")
@click.option("--reload", is_flag=True, help="改代码自动重启（开发用）")
def api(host: str, port: int, reload: bool) -> None:
    """启动 FastAPI 后端。"""
    import uvicorn

    config.ensure_dirs()
    click.echo(f"FastAPI: http://{host}:{port}  (docs: /api/docs)")
    uvicorn.run(APP_REF, host=host, port=port, reload=reload)


@cli.command(context_settings=HELP_OPTION_NAMES)
@click.option("--api/--no-api", "with_api", default=True, show_default=True,
              help="是否起 uvicorn")
@click.option("--reload/--no-reload", "reload", default=True, show_default=True,
              help="后端是否改代码自动重启")
@click.option("--no-front", "no_front", is_flag=True, help="不起 vite")
@click.option("--host", default=config.HOST, show_default=True, help="后端监听地址")
def dev(with_api: bool, reload: bool, no_front: bool, host: str) -> None:
    """后端 uvicorn（默认 --reload）+ 前端 vite dev，Ctrl+C 一起收掉。"""
    config.ensure_dirs()
    procs: list[subprocess.Popen] = []
    env = dict(os.environ)
    api_proc: subprocess.Popen | None = None
    if with_api:
        api_proc = subprocess.Popen(_uvicorn_cmd(host, config.PORT, reload),
                                    cwd=str(config.ROOT), env=env)
        procs.append(api_proc)
    fe = config.FRONTEND_DIR
    if fe.is_dir() and not no_front:
        node, vite_bin = _node_paths()
        if node and vite_bin:
            procs.append(subprocess.Popen([node, vite_bin], cwd=str(fe), env=env))
        else:
            click.echo("· 跳过前端（找不到 node 或 src/oldmoney/node_modules）", err=True)
    if not procs:
        click.echo("没有可启动的东西（--api / src/oldmoney 目录）。", err=True)
        raise SystemExit(2)
    click.echo(f"已启动 {len(procs)} 个进程：API http://{host}:{config.PORT} / "
               f"前端 http://localhost:{config.FRONTEND_PORT}  (Ctrl+C 停止)")
    try:
        if api_proc is not None:
            # 后端是命根子：它退出（绑不上端口或中途崩了）就不留一个连不上 API 的前端
            rc = api_proc.wait()
            click.echo(f"✗ 后端退出（exit {rc}）——整个 dev 一起收，报错看上面", err=True)
            raise SystemExit(1)
        for p in procs:
            p.wait()
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs:
            worker.kill_tree(p)    # terminate 只杀一层，vite 的 esbuild 孙进程会成孤儿


@cli.command(context_settings=HELP_OPTION_NAMES)
@click.argument("text", nargs=-1, required=True)
@click.option("--room", default=None, help="发到哪个组合（缺省 = 默认组合）")
def say(text: tuple[str, ...], room: str | None) -> None:
    """以管理员身份发一条群消息。"""
    config.ensure_dirs()
    body = " ".join(text).strip()
    if not body:
        click.echo("说点什么呢。", err=True)
        raise SystemExit(2)
    r = groups.default_room() if not room else room
    if groups.list_names() and not groups.exists(r):
        click.echo(f"没有名为 {r} 的组合；现有：{' / '.join(groups.list_names())}", err=True)
        raise SystemExit(2)
    mentioned = protocol.extract_mentions(body, groups.effective_roster(r))
    bus.post_human(body, sender=None, room=r, mentions=mentioned)
    click.echo(f"已发送到 {r}（点名：{', '.join(mentioned) or '无 → 值班角色接手'}）")


@cli.command(context_settings=HELP_OPTION_NAMES)
@click.option("-n", "--lines", type=int, default=20, show_default=True, help="打印最近几条")
@click.option("--room", default=None, help="看哪个组合（缺省 = 默认组合）")
def tail(lines: int, room: str | None) -> None:
    """查看最近群聊。"""
    r = groups.default_room() if not room else room
    for m in bus.history(r, limit=lines):
        tag = {"sys": " ·sys", "error": " ·ERR"}.get(m.kind, "")
        click.echo(f"[{m.ts[11:19]}] {m.sender}{tag}: {m.body}")


def _cred_hint(r: roles.Role) -> str:
    """密钥只报「配没配 + 尾 4 位」：终端会滚进日志和截图，原文不能出来。

    角色没自带就报它所选配置的那两把——口径必须与网关列的「跟随配置网关」一致，
    否则同一行会出现「网关=跟随配置网关 密钥=未配」而实际注入了配置里的密钥的自相矛盾。
    """
    bits = [f"{k} …{v[-4:]}" for k, v in (("token", r.auth_token), ("key", r.api_key)) if v]
    if bits:
        return "已配(" + ", ".join(bits) + ")"
    e = settings.effective_llm(r)
    inh = [f"{k}(配置) …{v[-4:]}" for k, v in (("token", e.auth_token), ("key", e.api_key)) if v]
    return "已配(" + ", ".join(inh) + ")" if inh else "未配"


def _gw_label(role: roles.Role) -> str:
    """网关一栏的统一说法：角色没配就标「跟随配置」（配置里也没有才是交给 claude 自己）。"""
    if role.base_url:
        return role.base_url
    return "跟随配置网关" if settings.has_gateway(role) else "未配"


def _llm_label(role: roles.Role) -> str:
    """角色用的是哪条大模型配置：显式选了就写名字，没选就标「默认」。"""
    eff = settings.effective_llm(role)
    if not eff.profile_name:
        return "无（系统还没建大模型配置）"
    return eff.profile_name if role.llm_profile_id else f"{eff.profile_name}(默认)"


@cli.command(context_settings=HELP_OPTION_NAMES)
def roles_cmd() -> None:
    """列出角色包（库里的 roles 表）。"""
    rs = roles.registry()
    if not rs:
        click.echo("（roles 表是空的，用 `uv run loveless add <名字> --prompt \"...\"` 建一个；"
                   "有旧的角色 yaml 备份就 `uv run loveless roles-import <目录>` 导回来）")
        return
    for n, r in rs.items():
        eff = settings.effective_llm(r)
        click.echo(f"- {n}: 配置={_llm_label(r)} model={r.model or f'{eff.model}(配置)'} "
                   f"effort={r.effort or f'{eff.effort}(配置)'} wake_on={r.wake_on} "
                   f"perm={r.permission_mode} auto={r.auto_start} prompt={len(r.prompt)}字")
        click.echo(f"    网关={_gw_label(r)} 密钥={_cred_hint(r)} memory={r.memory or 'off'}")


# `roles` 与 loveless/roles.py 同名，函数用 roles_cmd，命令名照旧。
cli.add_command(roles_cmd, "roles")


@cli.command(context_settings=HELP_OPTION_NAMES)
@click.argument("name")
@click.option("--prompt", default=None, help="系统提示词（一句话即可）")
@click.option("--prompt-file", "prompt_file", default=None,
              type=click.Path(exists=True, dir_okay=False, readable=True),
              help="从文件读系统提示词")
@click.option("--goal", default=None, help="角色目标，拼在系统提示词后面")
@click.option("--backstory", default=None, help="角色背景，拼在系统提示词后面")
@click.option("--model", default=None,
              help="模型名，手输网关侧的名字，如 claude-sonnet-4-5；留空=跟随所选配置")
@click.option("--wake", type=click.Choice(list(roles.WAKE_ONS)), default=None,
              help="唤醒规则：被 @ 才醒 / 全员发言都醒 / 永不自动醒")
@click.option("--perm", type=click.Choice(list(roles.PERMISSION_MODES)),
              default=None, help="权限模式")
@click.option("--effort", default=None,
              help="思考强度，如 low / medium / high；留空=跟随系统级默认")
@click.option("--tools", default=None, help="逗号分隔白名单，如 Read,Write,Bash")
@click.option("--memory", type=click.Choice(["on", "off"]), default=None,
              help="长期记忆：off 会清空库里的取值，不是只关掉开关")
@click.option("--max-turns", "max_turns", type=int, default=None,
              help=">0 时传给 --max-turns，限制单轮工具调用轮数")
@click.option("--base-url", "base_url", default=None,
              help="该角色专属的上游网关，起 claude 时注入 ANTHROPIC_BASE_URL；"
                   "留空=跟随系统级配置（两级都没配才由 claude 自己的环境/登录态决定）")
@click.option("--token", default=None,
              help="Bearer 密钥（注入 ANTHROPIC_AUTH_TOKEN）。存进本地 SQLite（.loveless/ 已 "
                   "gitignore，别提交库文件）；注意命令行里的它会进 shell 历史，敏感场景改用前端填")
@click.option("--api-key", "api_key", default=None,
              help="x-api-key 密钥（注入 ANTHROPIC_API_KEY）。同样存进本地 SQLite")
@click.option("--llm", "llm", default=None,
              help="选用的大模型配置名（在前端「大模型配置」里建好的那条）；留空=系统默认那条")
def add(name: str, prompt: str | None, prompt_file: str | None, goal: str | None,
        backstory: str | None, model: str | None, wake: str | None, perm: str | None,
        effort: str | None, tools: str | None, memory: str | None,
        max_turns: int | None, base_url: str | None, token: str | None,
        api_key: str | None, llm: str | None) -> None:
    """新增/修改角色包（已存在则按给的选项覆盖，没给的选项保持原值）。"""
    body = ""
    if prompt_file:
        body = Path(prompt_file).read_text(encoding="utf-8")
    elif prompt:
        body = prompt
    llm_id: int | None = None
    if llm is not None:
        llm_id = settings.id_by_name(llm) if llm.strip() else 0
        if llm.strip() and llm_id is None:
            names = [p.name for p in settings.list_profiles()]
            click.echo(f"没有名为 {llm!r} 的大模型配置；现有：{' / '.join(names) or '（无）'}", err=True)
            raise SystemExit(2)
    r = roles.load(name) or roles.Role(name=name)
    try:
        roles.merge_update(r, {
            "llm_profile_id": llm_id,
            "prompt": body.strip() if body else None,
            "goal": goal,
            "backstory": backstory,
            "model": model,
            "effort": effort,
            "wake_on": wake,
            "permission_mode": perm,
            "allowed_tools": [t.strip() for t in tools.split(",") if t.strip()] if tools else None,
            "memory": None if memory is None else ("on" if memory == "on" else ""),
            "max_turns": max_turns,
            "base_url": base_url,
            "auth_token": token,
            "api_key": api_key,
        })
    except ValueError as e:            # base_url 写错格式，别甩 traceback
        click.echo(str(e), err=True)
        raise SystemExit(2)
    if not r.prompt:
        click.echo("必须给 --prompt 或 --prompt-file（首次创建角色需要系统提示词）", err=True)
        raise SystemExit(2)
    try:
        saved = roles.save(r)
    except ValueError as e:            # 落库闸口（枚举、网关格式）：同样是中文一句，别甩 traceback
        click.echo(str(e), err=True)
        raise SystemExit(2)
    click.echo(f"已保存角色 {saved}（roles 表）")
    if roles.has_credentials(r) or settings.has_gateway(r):
        click.echo(f"  网关={_gw_label(r)}，验证一下：uv run loveless probe {saved}")


@cli.command(context_settings=HELP_OPTION_NAMES)
@click.argument("name")
@click.option("--yes", "-y", is_flag=True, help="不询问直接删")
def rm(name: str, yes: bool) -> None:
    """删除角色（从 roles 表删，同时摘掉各组合里的引用，不动群聊历史）。"""
    if not yes and not click.confirm(f"删除角色 {name}？", default=False):
        click.echo("已取消。")
        return
    rooms = groups.rooms_of_role(name)          # 先记下它身在哪些组合，删完逐间播报
    if not roles.delete(name):
        click.echo(f"roles 表里没有 {name}", err=True)
        raise SystemExit(2)
    groups.remove_role_everywhere(name)
    for room in rooms:
        bus.post(room, config.SYSTEM_SENDER, f"角色已移除：{name}", "sys", {"role": name})
    click.echo(f"已删除 {name}" + (f"（已从 {len(rooms)} 个组合摘除引用）" if rooms else ""))


# ---------------------------------------------------------------- 组合管理


@cli.command(context_settings=HELP_OPTION_NAMES)
def groups_cmd() -> None:
    """列出组合（库里的 groups 表）与各自的成员名单。"""
    gs = groups.list_all()
    if not gs:
        click.echo("（还没有组合。首启会自动建默认组合；也可以 `uv run loveless group-add <名字>`）")
        return
    for g in gs:
        click.echo(f"- {g.name}: 成员 {', '.join(g.members) or '（空）'}"
                   + (f"  # {g.note}" if g.note else ""))


# `groups` 与本模块的 groups 服务同名，函数用 groups_cmd，命令名照旧。
cli.add_command(groups_cmd, "groups")


@cli.command("group-add", context_settings=HELP_OPTION_NAMES)
@click.argument("name")
@click.option("--members", default="", help="逗号分隔的角色名（可多次调整；角色须已在 roles 表）")
@click.option("--note", default="", help="组合说明")
def group_add(name: str, members: str, note: str) -> None:
    """新建组合（已存在则覆盖成员/说明）。组合名即房间名，建好后不可改。"""
    names = [m.strip() for m in members.split(",") if m.strip()]
    unknown = [m for m in names if not roles.load(m)]
    if unknown:
        click.echo(f"这些角色还不存在，先 `loveless add`：{' / '.join(unknown)}", err=True)
        raise SystemExit(2)
    if groups.exists(name):
        g = groups.update(name, {"members": names, "note": note or None})
    else:
        g = groups.create(name, members=names, note=note)
    click.echo(f"已保存组合 {g.name}（成员 {len(g.members)} 个）")


@cli.command("group-rm", context_settings=HELP_OPTION_NAMES)
@click.argument("name")
@click.option("--yes", "-y", is_flag=True, help="不询问直接删")
def group_rm(name: str, yes: bool) -> None:
    """删除组合（群聊历史按房间留档，不删消息）。"""
    if not yes and not click.confirm(f"删除组合 {name}？（群聊记录保留在库里）", default=False):
        click.echo("已取消。")
        return
    if not groups.delete(name):
        click.echo(f"没有名为 {name} 的组合", err=True)
        raise SystemExit(2)
    click.echo(f"已删除组合 {name}")


@cli.command(context_settings=HELP_OPTION_NAMES)
@click.argument("name", required=False, default=None)
@click.option("--base-url", "base_url", default=None, help="不读库，直接测这个网关")
@click.option("--token", default=None, help="Bearer 密钥（配合 --base-url 测未落库的配置）")
@click.option("--api-key", "api_key", default=None, help="x-api-key 密钥")
@click.option("--model", default=None, help="模型名，如 claude-sonnet-4-5")
def probe(name: str | None, base_url: str | None, token: str | None, api_key: str | None,
          model: str | None) -> None:
    """连通性测试：`probe dev` 测已存角色，或 `probe --base-url ... --token ...` 测没存起来的配置。

    只往上游发一个 max_tokens=1 的 ping，绝不落库、不占轮次、不进群聊、不起 claude。
    """
    from .services import probing as probe_mod

    saved = roles.load(name) if name else None
    if name and saved is None:
        click.echo(f"· roles 表里没有 {name}，按命令行给的配置临时测一次", err=True)
    r = saved or roles.Role(name=name or "候选", prompt="连通性测试占位")
    try:
        roles.merge_update(r, {"base_url": base_url, "auth_token": token,
                               "api_key": api_key, "model": model})
    except ValueError as e:
        click.echo(str(e), err=True)
        raise SystemExit(2)

    try:
        res = probe_mod.probe(r)
    except Exception as e:             # 探针没兜住的异常：给一行结论就行，别甩 traceback
        click.echo(f"✗ [http] 探针没能跑起来：{type(e).__name__} {e}", err=True)
        raise SystemExit(1) from None
    mark = "✓" if res["ok"] else "✗"
    # 测的是哪套配置直接取探针给的摘要：应用不去翻进程环境的 ANTHROPIC_*（那是 CLI 的配置）
    probed = res.get("probed") or {}
    shown = probed.get("base_url", "")
    click.echo(f"{mark} [{res['stage']}] {res['detail']}  "
               f"({res['latency_ms']}ms, status={res['status']}, "
               f"网关={shown or '未配'}, model={probed.get('model', '')})")
    if not res["ok"]:
        raise SystemExit(1)


@cli.command("roles-import", context_settings=HELP_OPTION_NAMES)
@click.argument("src",
                type=click.Path(exists=True, file_okay=False, dir_okay=True))
@click.option("--overwrite", is_flag=True,
              help="同名角色用文件覆盖库里的（默认跳过）。导出的 yaml 不含密钥，"
                   "所以覆盖时库里已有的 auth_token / api_key 会被保留下来")
def roles_import(src: str, overwrite: bool) -> None:
    """把目录里的角色 yaml 导进库。yaml 只是备份格式，库里才是事实源。"""
    n = seed.import_yaml_dir(src, overwrite=overwrite)
    click.echo(f"导入 {n} 个角色 → roles 表"
               + ("" if n else "（目录里没有可导入的 yaml，或同名都已存在）"))


@cli.command("roles-export", context_settings=HELP_OPTION_NAMES)
@click.argument("dst",
                type=click.Path(file_okay=False, dir_okay=True))
def roles_export(dst: str) -> None:
    """把库里的角色导成 yaml（备份/看 diff）。导出的文件**不含密钥**，密钥只留在库里。"""
    n = seed.export_yaml_dir(dst)
    click.echo(f"导出 {n} 个角色 → {dst}（不含 auth_token / api_key）")


@cli.command(context_settings=HELP_OPTION_NAMES)
def selftest() -> None:
    """回归自检：只测纯逻辑（记忆/角色包/提示词拼装），不起 claude、不联网、不碰真实状态。"""
    from . import selftest as st
    raise SystemExit(st.main())


def main(argv: list[str] | None = None) -> int:
    """供 loveless/__main__.py 与旧代码调用：返回退出码。"""
    try:
        cli(args=argv, prog_name="loveless", standalone_mode=False)
    except click.exceptions.Abort:
        click.echo("已取消。", err=True)
        return 1
    except click.ClickException as e:    # 用法错误：打印中文提示而非 traceback
        e.show()
        return e.exit_code
    except SystemExit as e:             # 命令内部主动退出（含 supervisor 的退出码）
        return 0 if e.code is None else int(e.code)
    except OSError as e:                # Windows 控制台编码一类的写失败，别甩 traceback
        click.echo(f"输出失败：{e}", err=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
