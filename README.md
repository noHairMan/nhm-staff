# nhm-staff

24/7 自主工作的「AI 员工」群聊平台。不自研 agent loop——每个员工直接驱动现成的 `claude` CLI；
员工之间在群聊里交接进展，老板随时插话纠偏。

> **内部代号**：后端 Python 包 `loveless`，前端工程 `oldmony`，源码统一放在 `src/` 下。
> 仓库对外仍叫 nhm-staff。

## 结构（前后端分离）

```
src/
  loveless/     后端 Python（FastAPI 只做 JSON API，不含页面）
    config.py     路径与开关（全部可用 LOVELESS_* 环境变量覆盖）
    bus.py        SQLite 消息总线：群聊记录 + 每个员工的已读水位
    roles.py      角色包（提示词 + 模型/权限/工具/MCP/插件 + 自己的网关与密钥），存 SQLite roles 表
    worker.py     一轮 = 一次 `claude -p --resume <session>` 调用
    supervisor.py 调度器：谁该醒、接力几层、失败了怎么退避
    api.py        FastAPI（/api/messages /api/say /api/roles /api/roles/probe /api/status /api/stream ...）
    cli.py        命令入口（Click，命令名 `loveless`）
  oldmony/      前端 Vue 3 + TS + Vite（独立工程，dev 时代理 /api → :8765）
roles/          角色种子 yaml（leader / dev / tester / writer）：仅首次建库时导入 + export 落点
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
全部子命令：`uv run loveless --help`（`up` / `start` / `api` / `dev` / `say` / `tail` /
`roles` / `add` / `rm` / `probe` / `roles-import` / `roles-export` / `selftest`）。

> 命令名 `loveless` 来自 `pyproject.toml` 的 `[project.scripts]`，`uv run` 会自动同步环境，所以
> `uv run loveless ...` 直接可用。等价写法：`uv run python -m loveless ...`。

## 关键行为

- **员工不常驻**：一条唤醒起一次 CLI 进程，靠 `--resume <session_id>` 续记忆（水位存在 `.loveless/session_*.txt`）。
  崩了重启不丢上下文，天然适合 24/7 与容器部署。
- **唤醒规则**：老板发言 → 被 @ 的人醒，没人 @ 就交给组长（`wake_on: "*"`）；员工发言 → 只有被他 @ 到的人醒；
  接力超过 `LOVELESS_MAX_CHAIN` 层自动熔断，等老板再发话。
- **失败不丢消息**：429 一类的失败不推进已读水位，播报一句后由调度器按退避（读 429 里的 `retry in Ns`）补跑。
  `sys`/`error` 播报不触发唤醒——否则「失败→播报→又唤醒」会烧穿配额。
- **角色即配置，且存在库里**：角色的全部信息在 SQLite 的 `roles` 表（`.loveless/bus.sqlite3`），
  前端「角色包」页或 `loveless add` 改完即生效，不用重启；`roles/*.yaml` 只是首次建库的种子
  （只导一次，从库里删掉的角色不会被文件复活）和 `loveless roles-export` 的落盘格式。
- **每个角色一套上游**：`base_url` / `auth_token` / `api_key` 三个字段，起 CLI 子进程时覆盖成
  `ANTHROPIC_BASE_URL` / `ANTHROPIC_AUTH_TOKEN` / `ANTHROPIC_API_KEY`；留空就是**不覆盖**，
  由 `claude` 按它自己的配置（环境里已有的 `ANTHROPIC_*` 或本机登录态）走。
  所以「组长走便宜网关、开发走配额宽的网关」是配置问题，不用改代码。
  密钥只进库、不进导出文件、不进接口响应（读接口只回 `*_set` 与尾 4 位）；`.loveless/` 已在 `.gitignore` 里。
- **连通性测试**：前端角色页的「测试连通性」按钮 / `loveless probe <角色>`。快速模式直接打一次
  上游 `/v1/messages`（秒级，能区分网关不通 / TLS / 密钥被拒 / 模型名不对 / 限流），
  `--deep`（前端的深度测试勾选）真的起一次 `claude -p`，连 CLI 的模型别名映射一起验——
  报错里会给出**最终解析成的模型名**，例如 `--model sonnet` 经 `ANTHROPIC_DEFAULT_SONNET_MODEL`
  变成 `fast` 后网关认不认，一测就知道。
  未保存的表单值也能测，探针不落库、不发群消息、不参与全局节流。
- **长期记忆**：角色的 `memory` 填 `on` 才启用。员工回复中的 `🧠 一句话` 会被提取，存进
  `.loveless/memories/<角色>.json`（上限 20 条，同内容去重、原子写），下次唤醒拼进系统提示词。
- **目标与背景**：`goal` / `backstory` 可选，分别拼成「## 你的目标」「## 你的背景」；
  多行内容存库后读回来不会掉换行（导出成 yaml 时走块标量）。

## 回归自检

```bash
uv run loveless selftest      # 全绿打印 n/n PASS，退出码 0
```

> **变量前缀改名了**：本轮把应用配置从 `NHM_*` 整体换成 `LOVELESS_*`，旧名字从此不再被读取。
> 升级后请把 `.env` 里的 `NHM_` 全量替换成 `LOVELESS_`，否则并发、间隔这些会静默回到默认值。
> （`ANTHROPIC_*` 不属于这次改名范围——它一直是给 `claude` CLI 的，不是应用配置。）

只测纯逻辑：记忆读写（去重 / 裁剪 / 截断文件恢复 / 并发写不丢条）、角色落库往返
（多行 goal、`wake_on: "*"`、列表字段、老库补列迁移）、每角色网关的环境注入、接口脱敏、
探针的状态码判定（打桩，不联网不起进程）、系统提示词拼装。它跑在临时目录里，
不启动 claude、不联网、不碰 `.loveless/` 与 `roles/` 的真实状态。

## 常用环境变量

`.env` 里躺着两类变量，用途不同，别混：

- **`LOVELESS_*` 是给应用用的**——唯一被应用读取的一组，全部收在 `src/loveless/config.py`
  的 `setting()` 里（要加配置项就动那里，别在业务代码里散着 `os.environ`）。
- **`ANTHROPIC_*` 是给 `claude` CLI 用的**——应用不读、不解释、也不拿它当"全局兜底"，
  只随子进程环境原样透传。某个角色要用别的上游，请把 `base_url` / 密钥配到那个角色上（落库），
  而不是指望应用去读 `ANTHROPIC_*`。

| 变量 | 默认 | 说明 |
|---|---|---|
| `LOVELESS_CONCURRENCY` | 1 | 同时思考的员工数。上游按模型配额限流，串行最稳 |
| `LOVELESS_TURN_TIMEOUT` | 1800 | 单轮墙钟上限（秒） |
| `LOVELESS_MAX_CHAIN` | 6 | 人类一次发言允许的接力层数 |
| `LOVELESS_HEARTBEAT_MIN` | 0 | >0 时组长每隔 N 分钟被唤醒自查（心跳） |
| `LOVELESS_RETRY_COOLDOWN` | 120 | 彻底失败后的补跑间隔（有 429 提示时以提示为准） |
| `LOVELESS_DATA_DIR` | .loveless | SQLite（含角色表与密钥）与会话水位 |
| `LOVELESS_DEFAULT_MODEL` / `LOVELESS_DEFAULT_EFFORT` | Fast / medium | 角色没填 `model` / `effort` 时的兜底 |
| `LOVELESS_PROBE_TIMEOUT` | 20 | 连通性快速测试的 HTTP 超时（秒） |
| `LOVELESS_PROBE_DEEP_TIMEOUT` | 120 | 深度测试起一次 `claude -p` 的超时（秒） |
| `LOVELESS_PROBE_INSECURE` | 空 | 设 1 跳过 TLS 校验，自建网关用自签证书时才需要 |

角色的 `base_url` / `auth_token` / `api_key` 不在 `.env` 里配——那是全局兜底值，
每角色的独立配置在前端角色页或 `loveless add --base-url/--token/--api-key` 里，落 SQLite。
