"""命令行入口：起调度器 / 起 API / 发言 / 管角色。

    python -m staff.cli start            # 只跑调度器（群聊大脑）
    python -m staff.cli api              # 只跑 FastAPI（前端连它）
    python -m staff.cli dev              # 同时起 API + 前端 vite（开发用）
    python -m staff.cli say "任务内容"    # 以老板身份往群里发一条
    python -m staff.cli tail             # 打印最近群聊
    python -m staff.cli roles / add      # 角色包管理
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

from . import bus, config, roles


def cmd_start(a: argparse.Namespace) -> int:
    from . import supervisor

    return supervisor.main(once=a.once)


def cmd_api(a: argparse.Namespace) -> int:
    import uvicorn

    config.ensure_dirs()
    print(f"FastAPI: http://{a.host}:{a.port}  (docs: /api/docs)")
    uvicorn.run("staff.api:app", host=a.host, port=a.port, reload=a.reload)
    return 0


def _node_paths() -> tuple[str | None, str | None]:
    """返回 (node 可执行文件路径, node_modules 里的 vite 入口)。

    不用 npm.cmd：Windows 下 CreateProcess 无法直接跑批处理（要 cmd /c 包装），
    直接拿 node.exe 跑 vite 的 bin 脚本最稳，也顺带绕开 npm 的包装层。
    """
    from shutil import which

    node = which("node") or which("node.exe")
    if not node:
        exe = "node.exe" if os.name == "nt" else "node"
        for d in (r"C:\Users\nhm\.local\nodejs", os.path.expanduser("~/nodejs/bin"),
                  "/usr/local/bin"):
            if os.path.isfile(os.path.join(d, exe)):
                node = os.path.join(d, exe)
                break
    vite = None
    for cand in ("node_modules/vite/bin/vite.js",
                 "node_modules/.bin/vite", "node_modules/.bin/vite.js"):
        p = config.ROOT / "frontend" / Path(cand)
        if p.is_file():
            vite = str(p)
            break
    return node, vite


def _spawn(cmd: list[str], cwd: Path, log, env: dict[str, str] | None = None) -> subprocess.Popen:
    return subprocess.Popen(cmd, cwd=str(cwd), env=env or dict(os.environ),
                            stdout=log, stderr=subprocess.STDOUT)


def cmd_up(a: argparse.Namespace) -> int:
    """一键起全部：调度器 + FastAPI（同一进程）+ 前端 vite。Ctrl+C 全收。

    调度器和 API 合在一个进程里跑（API 线程内嵌 supervisor 主循环），
    共用同一份 SQLite，起停都省事。
    """
    import threading

    config.ensure_dirs()
    logs = config.LOG_DIR / "up"
    logs.mkdir(parents=True, exist_ok=True)
    procs: list[subprocess.Popen] = []
    stop = threading.Event()

    from . import supervisor
    sup = supervisor.Supervisor()
    th = threading.Thread(target=sup.run, daemon=True, name="supervisor")
    th.start()
    print("✓ 调度器已启动（心跳/接力/补跑工作中）")

    import uvicorn

    uconf = uvicorn.Config("staff.api:app", host=config.HOST, port=config.PORT,
                           log_level="warning")
    server = uvicorn.Server(uconf)
    th2 = threading.Thread(target=server.run, daemon=True, name="api")
    th2.start()
    print(f"✓ FastAPI: http://{config.HOST}:{config.PORT}  (接口文档 /api/docs)")

    fe = config.ROOT / "frontend"
    vite = None
    if fe.is_dir() and not a.no_front:
        node, vite_bin = _node_paths()
        if not node or not vite_bin:
            print("· 找不到 node 或 frontend/node_modules（先 cd frontend && npm install），"
                  "跳过前端；后端照常运行")
        else:
            try:
                vf = open(logs / "vite.log", "w", encoding="utf-8")
                vite = _spawn([node, vite_bin], fe, vf)
                procs.append(vite)
                print("✓ 前端启动中 → http://localhost:5173  (日志 .staff/logs/up/vite.log)")
            except OSError as e:      # 起前端失败不该连带拖垮调度器与 API
                print(f"· 前端启动失败：{e}；后端照常运行")
                vite = None
    else:
        print("· 未起前端（frontend/ 缺失或 --no-front）；后端 API 仍可用")

    print("\n全部就绪。Ctrl+C 退出（会一并收掉前端）。\n")
    try:
        while not stop.is_set():
            if vite and vite.poll() is not None:
                print("前端进程退出，详见 .staff/logs/up/vite.log（后端与调度器继续运行）")
                procs.remove(vite)
                vite = None
            stop.wait(2)
    except KeyboardInterrupt:
        print("\n正在停止……")
    finally:
        sup.stop.set()
        server.should_exit = True
        for p in procs:
            p.terminate()
    return 0


def cmd_dev(a: argparse.Namespace) -> int:
    """后端 uvicorn --reload + 前端 vite dev，Ctrl+C 一起收掉。"""
    config.ensure_dirs()
    procs: list[subprocess.Popen] = []
    env = dict(os.environ)
    if a.api:
        procs.append(subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "staff.api:app",
             "--host", "127.0.0.1", "--port", str(config.PORT), "--reload"],
            cwd=str(config.ROOT), env=env))
    fe = config.ROOT / "frontend"
    if fe.is_dir() and not a.no_front:
        node, vite_bin = _node_paths()
        if node and vite_bin:
            procs.append(subprocess.Popen([node, vite_bin], cwd=str(fe), env=env))
        else:
            print("· 跳过前端（找不到 node 或 frontend/node_modules）", file=sys.stderr)
    if not procs:
        print("没有可启动的东西（--api / frontend 目录）。", file=sys.stderr)
        return 2
    print(f"已启动 {len(procs)} 个进程：API http://127.0.0.1:{config.PORT} / "
          f"前端 http://localhost:5173  (Ctrl+C 停止)")
    try:
        for p in procs:
            p.wait()
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs:
            p.terminate()
    return 0


def cmd_say(a: argparse.Namespace) -> int:
    config.ensure_dirs()
    text = " ".join(a.text).strip()
    if not text:
        print("说点什么呢。", file=sys.stderr)
        return 2
    mentioned = [w for w in roles.list_names() if f"@{w}" in text]
    bus.post(config.ROOM, "老板", text, "msg", {"human": True, "mentions": mentioned})
    print(f"已发送（点名：{', '.join(mentioned) or '无 → leader 接手'}）")
    return 0


def cmd_tail(a: argparse.Namespace) -> int:
    for m in bus.history(config.ROOM, limit=a.n):
        tag = {"sys": " ·sys", "error": " ·ERR"}.get(m.kind, "")
        print(f"[{m.ts[11:19]}] {m.sender}{tag}: {m.body}")
    return 0


def cmd_roles(a: argparse.Namespace) -> int:
    rs = roles.load_all()
    if not rs:
        print("（还没有角色包，用 `python -m staff.cli add <名字> --prompt \"...\"` 建一个）")
        return 0
    for n, r in rs.items():
        print(f"- {n}: model={r.model} effort={r.effort} wake_on={r.wake_on} "
              f"perm={r.permission_mode} auto={r.auto_start} prompt={len(r.prompt)}字")
    return 0


def cmd_add(a: argparse.Namespace) -> int:
    prompt = ""
    if a.prompt_file:
        prompt = open(a.prompt_file, encoding="utf-8").read()
    elif a.prompt:
        prompt = a.prompt
    r = roles.load(a.name) or roles.Role(name=a.name)
    if prompt:
        r.prompt = prompt.strip()
    if a.model:
        r.model = a.model
    if a.wake:
        r.wake_on = a.wake
    if a.perm:
        r.permission_mode = a.perm
    if a.tools:
        r.allowed_tools = [t.strip() for t in a.tools.split(",") if t.strip()]
    if not r.prompt:
        print("必须给 --prompt 或 --prompt-file（首次创建角色需要系统提示词）", file=sys.stderr)
        return 2
    p = roles.save(r)
    print(f"已保存角色 {a.name} → {p}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="staff", description="nhm-staff AI 员工群聊")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("up", help="一键起全部：调度器 + API + 前端（推荐）")
    s.add_argument("--no-front", action="store_true", help="不起前端")
    s.set_defaults(fn=cmd_up)

    s = sub.add_parser("start", help="只启动调度器（群聊大脑，不提供服务）")
    s.add_argument("--once", action="store_true", help="处理完队列即退出（测试用）")
    s.set_defaults(fn=cmd_start)

    s = sub.add_parser("api", help="启动 FastAPI 后端")
    s.add_argument("--host", default=config.HOST)
    s.add_argument("--port", type=int, default=config.PORT)
    s.add_argument("--reload", action="store_true")
    s.set_defaults(fn=cmd_api)

    s = sub.add_parser("dev", help="同时起 API 与前端（开发）")
    s.add_argument("--no-front", action="store_true", help="不起 vite")
    s.add_argument("--api", action="store_true", default=True, help="起 uvicorn（默认开）")
    s.set_defaults(fn=cmd_dev)

    s = sub.add_parser("say", help="以老板身份发一条群消息")
    s.add_argument("text", nargs="+")
    s.set_defaults(fn=cmd_say)

    s = sub.add_parser("tail", help="查看最近群聊")
    s.add_argument("-n", type=int, default=20)
    s.set_defaults(fn=cmd_tail)

    s = sub.add_parser("roles", help="列出角色包")
    s.set_defaults(fn=cmd_roles)

    s = sub.add_parser("add", help="新增/修改角色包")
    s.add_argument("name")
    s.add_argument("--prompt")
    s.add_argument("--prompt-file")
    s.add_argument("--model")
    s.add_argument("--wake", choices=["@me", "*", "off"])
    s.add_argument("--perm", dest="perm",
                   choices=["manual", "acceptEdits", "auto", "bypassPermissions"])
    s.add_argument("--tools", help="逗号分隔，如 Read,Write,Bash")
    s.set_defaults(fn=cmd_add)
    return p


def main(argv: list[str] | None = None) -> int:
    a = build_parser().parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    raise SystemExit(main())
