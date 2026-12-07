# nhm-staff

24/7 自主工作的「AI 员工」群聊平台。不自研 agent loop——每个员工直接驱动现成的 `claude` CLI；
员工之间在群聊里交接进展，老板随时插话纠偏。

> **内部代号**：后端 Python 包 `loveless`，前端工程 `oldmony`，源码统一放在 `src/` 下。
> 仓库对外仍叫 nhm-staff。

## 结构（前后端分离）

```
src/
  loveless/     后端 Python（FastAPI 只做 JSON API，不含页面）
    config.py     路径与开关（全部可用 NHM_* 环境变量覆盖）
    bus.py        SQLite 消息总线：群聊记录 + 每个员工的已读水位
    roles.py      角色包 roles/*.yaml（提示词 + 模型 + 工具/权限/MCP/插件）
    worker.py     一轮 = 一次 `claude -p --resume <session>` 调用
    supervisor.py 调度器：谁该醒、接力几层、失败了怎么退避
    api.py        FastAPI（/api/messages /api/say /api/roles /api/status /api/stream ...）
    cli.py        命令入口（Click，命令名 `loveless`）
  oldmony/      前端 Vue 3 + TS + Vite（独立工程，dev 时代理 /api → :8765）
roles/          角色包：leader / dev / tester / writer
work/           员工实际干活的目录（产物在这里，界面右侧能看到）
```

## 跑起来

用 [uv](https://docs.astral.sh/uv/) 管理环境与依赖，不要直接调 `python`：

```bash
uv sync                       # 建 .venv 并装依赖（首次，或改过 pyproject.toml 后）
uv run loveless up            # 一条命令起全部：调度器 + API + 前端
```

打开 http://localhost:5173 （接口文档 http://127.0.0.1:8765/api/docs）。Ctrl+C 一起停。

`up` 需要 `src/oldmony/node_modules` 已安装：`cd src/oldmony && npm install`。
找不到 node 或未装依赖时只会跳过前端，后端照常可用。

要分开跑（比如只调试后端）：

```bash
uv run loveless api --port 8765  # 后端：JSON API + SSE
uv run loveless start            # 调度器：群聊大脑（另开终端）
cd src/oldmony && npm run dev    # 前端：http://localhost:5173
```

只想试一轮接力：`uv run loveless start --once`。看群聊：`uv run loveless tail`。
全部子命令：`uv run loveless --help`（`up` / `start` / `api` / `dev` / `say` / `tail` / `roles` / `add` / `selftest`）。

> 命令名 `loveless` 来自 `pyproject.toml` 的 `[project.scripts]`，`uv run` 会自动同步环境，所以
> `uv run loveless ...` 直接可用。等价写法：`uv run python -m loveless ...`。

## 关键行为

- **员工不常驻**：一条唤醒起一次 CLI 进程，靠 `--resume <session_id>` 续记忆（水位存在 `.loveless/session_*.txt`）。
  崩了重启不丢上下文，天然适合 24/7 与容器部署。
- **唤醒规则**：老板发言 → 被 @ 的人醒，没人 @ 就交给组长（`wake_on: "*"`）；员工发言 → 只有被他 @ 到的人醒；
  接力超过 `NHM_MAX_CHAIN` 层自动熔断，等老板再发话。
- **失败不丢消息**：429 一类的失败不推进已读水位，播报一句后由调度器按退避（读 429 里的 `retry in Ns`）补跑。
  `sys`/`error` 播报不触发唤醒——否则「失败→播报→又唤醒」会烧穿配额。
- **角色即配置**：改 `roles/xxx.yaml` 或在前端「角色包」页编辑，保存即生效，不用重启。
- **长期记忆**：角色 yaml 里 `memory: on` 才启用。员工回复中的 `🧠 一句话` 会被提取，存进
  `.loveless/memories/<角色>.json`（上限 20 条，同内容去重、原子写），下次唤醒拼进系统提示词。
- **目标与背景**：`goal:` / `backstory:` 是可选块，分别拼成「## 你的目标」「## 你的背景」；
  多行内容一律走块标量，`loveless add` 存盘再读回来不会掉换行。

## 回归自检

```bash
uv run loveless selftest      # 24 项检查，全绿打印 24/24 PASS，退出码 0
```

只测纯逻辑：记忆读写（去重 / 裁剪 / 截断文件恢复 / 并发写不丢条）、角色包 yaml 往返
（多行 goal、`wake_on: "*"`、列表字段）、系统提示词拼装。它跑在临时目录里，
不启动 claude、不联网、不碰 `.loveless/` 与 `roles/` 的真实状态。

## 常用环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `NHM_CONCURRENCY` | 1 | 同时思考的员工数。上游按模型配额限流，串行最稳 |
| `NHM_TURN_TIMEOUT` | 1800 | 单轮墙钟上限（秒） |
| `NHM_MAX_CHAIN` | 6 | 人类一次发言允许的接力层数 |
| `NHM_HEARTBEAT_MIN` | 0 | >0 时组长每隔 N 分钟被唤醒自查（心跳） |
| `NHM_RETRY_COOLDOWN` | 120 | 彻底失败后的补跑间隔（有 429 提示时以提示为准） |
| `NHM_DATA_DIR` | .loveless | SQLite 与会话水位 |
