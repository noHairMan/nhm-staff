# nhm-staff

24/7 自主工作的「AI 员工」群聊平台。不自研 agent loop——每个员工直接驱动现成的 `claude` CLI；
员工之间在群聊里交接进展，管理员随时介入纠偏。

> **内部代号**：后端 Python 包 `loveless`，前端工程 `oldmoney`，源码统一放在 `src/` 下。
> 仓库对外仍叫 nhm-staff。

## 结构（前后端分离）

```
src/
  loveless/       后端 Python（FastAPI 只做 JSON API，不含页面），按层分包：
    config.py       路径与开关（全部可用 LOVELESS_* 环境变量覆盖）
    core/           基座三层：db（一条共享连接 + 一把可重入锁、会话、建表与轻量迁移）
                    · errors（域错误）· fastapi（LovelessAPI/LovelessRouter 基座）
    schemas/        数据定义（pydantic）包：base·role·chat·llm·group·api·probe·constants
                    —— 角色/消息/轮次/组合等记录 + API 请求体 + API 响应体
    models/         表定义（SQLAlchemy ORM）包：role·chat·llm·group——列、类型、索引，
                    以及 行 ↔ 记录 的转换
    services/       仓储与领域规则：room（消息总线+已读水位）· roles（角色包规则）
                    · groups（组合=房间+成员名单）· profiles（llm_profiles 配置与解析链）
                    · seed（yaml 备份导入/导出）
                    · memory · probing（连通性探针）· board · broadcast
                    · masking（密钥脱敏）· protocol
    runtime/        进程层：env · worker（一轮 = 一次 `claude -p --resume <session>` 调用，
                    会话按 房间×角色 分文件）· supervisor（每组合一个调度器 + Fleet 跟随组合表启停）
    api/            FastAPI 路由 chat·roles·profiles·status·groups 五 router + app.py 组合根
                    （/api/messages /api/say /api/roles /api/llm-profiles /api/groups /api/status /api/stream ...）
    cli.py          命令入口（Click，命令名 `loveless`）
    selftest.py     回归自检 runner + tests/ 用例树（core/models/services/runtime/api/contract）
  oldmoney/        前端 Vue 3 + TS + Vite（独立工程，dev 时代理 /api → :8765）
work/             员工实际干活的目录（产物在这里，界面右侧能看到）
```

分层方向：`api → services → core/models`，禁反向；`cli` / `selftest` 是组合根
与门禁例外层（方向表由 `t_package_layering_rules_hold` 机械咬住）。

数据这条线分三层，谁是什么的事实源要说得清：

| 想知道… | 去读 |
|---|---|
| 一个字段叫什么、什么类型、能不能为空、出接口长什么样 | `schemas/` 包 |
| 一张表有哪些列、什么索引、老库怎么补 | `models/` 包（+ `core/db.migrate()`） |
| 一次请求/响应的 JSON 契约 | `api/` 各路由的 `response_model`，或 `/api/docs` |
| 前端类型 | `src/oldmoney/src/types.ts`（有自检逐字段比对后端模型） |

**给角色加一个字段 = 改两处**：`schemas.RoleBase` 加字段、`models.RoleRow` 加列。
DDL 不再从字段反推，漏改第二处由 `t_role_fields_and_columns_stay_in_sync` 咬住；
列本身不用手写迁移脚本——`db.migrate()` 在开库时给存量表 `ALTER ADD COLUMN`。


## 跑起来

用 [uv](https://docs.astral.sh/uv/) 管理环境与依赖，不要直接调 `python`：

```bash
uv sync                       # 建 .venv 并装依赖（首次，或改过 pyproject.toml 后）
uv run loveless up            # 一条命令起全部：调度器 + API + 前端
```

打开 http://localhost:5173 （接口文档 http://127.0.0.1:8765/api/docs）。Ctrl+C 一起停。

`up` 需要 `src/oldmoney/node_modules` 已安装：`cd src/oldmoney && npm install`。
找不到 node 或未装依赖时只会跳过前端，后端照常可用。
API 端口被占/绑不上时 `up` 与 `dev` 当场报错退出——不会跑出一个没有后端的「全部就绪」空壳。

要分开跑（比如只调试后端）：

```bash
uv run loveless api --port 8765  # 后端：JSON API + SSE
uv run loveless start            # 调度器：群聊大脑（另开终端）
cd src/oldmoney && npm run dev    # 前端：http://localhost:5173
```

只想试一轮接力：`uv run loveless start --once`。看群聊：`uv run loveless tail`（`--room` 选组合）。
全部子命令：`uv run loveless --help`（`up` / `start` / `api` / `dev` / `say` / `tail` /
`roles` / `add` / `rm` / `groups` / `group-add` / `group-rm` / `probe` /
`roles-import` / `roles-export` / `selftest`）。

> 命令名 `loveless` 来自 `pyproject.toml` 的 `[project.scripts]`，`uv run` 会自动同步环境，所以
> `uv run loveless ...` 直接可用。等价写法：`uv run python -m loveless ...`。

## 关键行为

- **组合（多群聊）**：一个组合 = 一条独立群聊（组合名即房间名，建好不可改）+ 一份成员名单。
  每个组合一个调度器（`runtime.supervisor.Fleet` 跟随组合表启停），唤醒/点名/值班监督/
  接力熔断**只在组内成员里生效**——跨组合 @ 视同路人。组合表为空时首启自动建默认组合
  （收编现有全部角色），老库升级零感知连续。删除组合不删群聊历史（按房间留档在库里）。
- **角色可复用**：角色住在 `roles` 表，组合只存角色名的引用——同一角色可以进任意多个
  组合，配置只有一份。claude 会话按 **房间×角色** 分文件（`session_<房间>_<角色>.txt`），
  同一角色在两个组合里的上下文互不串；旧的单文件 `session_<角色>.txt` 作只读回退
  （默认房间续上老上下文，新组合从零开始）。删角色时引用从各组合自动摘除。
- **员工不常驻**：一条唤醒起一次 CLI 进程，靠 `--resume <session_id>` 续记忆。
  崩了重启不丢上下文，天然适合 24/7 与容器部署。
- **唤醒规则**：管理员发言 → 被 @ 的角色醒，没人 @ 就交给值班角色（`wake_on: "*"`）；员工发言 → 只有被 @ 到的角色醒；
  接力超过 `LOVELESS_MAX_CHAIN` 层自动熔断，等管理员再次发言。
- **失败不丢消息**：429 一类的失败不推进已读水位，播报一句后由调度器按退避（读 429 里的 `retry in Ns`）补跑。
  `sys`/`error` 播报不触发唤醒——否则「失败→播报→又唤醒」会烧穿配额。
- **角色即配置，且存在库里**：角色的全部信息在 SQLite 的 `roles` 表（`.loveless/bus.sqlite3`），
  前端「角色包」页或 `loveless add` 改完即生效，不用重启；仓库不内置任何角色，
  `loveless roles-import/export <目录>` 用 yaml 做备份往返（导出文件不含密钥）。
- **每个角色一套上游**：`base_url` / `auth_token` / `api_key` 三个字段，起 CLI 子进程时覆盖成
  `ANTHROPIC_BASE_URL` / `ANTHROPIC_AUTH_TOKEN` / `ANTHROPIC_API_KEY`；留空就是**不覆盖**，
  由 `claude` 按它自己的配置（环境里已有的 `ANTHROPIC_*` 或本机登录态）走。
  所以「不同角色走不同网关」是配置问题，不用改代码。
  密钥只进库、不进导出文件、不进接口响应（读接口只回 `*_set` 与尾 4 位）；`.loveless/` 已在 `.gitignore` 里。
- **大模型配置有两级**：系统级是 `llm_profiles` 表里的多条具名配置（前端「角色包」页顶上的
  「大模型配置」卡片，或 `/api/llm-profiles` 一组接口维护），恰有一条 `is_default`——库里
  首条自动成为默认，删除默认时顺延给剩下第一条，删某条配置时引用它的角色挪回跟随默认。
  `roles-export`/`roles-import` 往返同样带上角色的选择：yaml 里按**名字**写
  `llm_profile: 配置名`（id 跨库不稳定），回灌按名字解析回 id，查不到回落跟随默认——
  备份恢复不丢选择。
  角色级是 `roles` 表的字段，角色用 `llm_profile_id` 选一条跟随（0、或指向的配置已不存在
  = 跟默认那条）；角色自己填了的 `model` / `effort` / 网关三件套**逐字段覆盖**所选配置
  ——可以只填 model、网关继续跟配置走。角色和所选配置都没填的 `model`/`effort` 回落
  `LOVELESS_DEFAULT_MODEL` / `LOVELESS_DEFAULT_EFFORT`，网关回落「不覆盖，由 claude 自己决定」。
  解析链只有 `settings.effective_llm` 一份（worker 拼参数、探针测配置都吃它）；
  「角色页」的连通性测试测的也是解析后的生效配置。
- **连通性测试**：前端角色页的「测试连通性」按钮 / `loveless probe <角色>`。**只做最小化探测**——
  往上游打一个 `max_tokens=1` 的 ping 就收工（秒级，能区分网关不通 / TLS / 密钥被拒 / 模型名不对 / 限流），
  不起 `claude` 子进程、不占员工配额、不落库、不发群消息，所以填表途中可以反复点。
  未保存的表单值也能测；同一角色同时只放一个探针。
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
（多行 goal、`wake_on: "*"`、列表字段、老库补列迁移）、库层（事务回滚、只读会话拒写、
水位锚点语义、结构版本对不上时清空重建只保配置）、**每个接口的响应契约**（TestClient 直接打端点：
键集、类型、null 口径、校验失败的 400 文案、密钥永不外泄）、
**跨语言契约**（`types.ts` 的 interface 字段集逐个比对后端模型，前端 `r.json()` 是无校验
cast，后端悄悄改键名只有这里会响）、每角色网关的环境注入、探针的状态码判定（打桩，不联网
不起进程）、系统提示词拼装。它跑在临时目录里，不启动 claude、不联网、
不碰 `.loveless/` 的真实状态。

## 改表结构怎么办（预发布阶段的口径）

**没发布过正式版本，所以群聊记录是开发数据：结构对不上就清空重建，不写保历史的迁移。**

改了 `models/` 包里的列，就把 `models.SCHEMA_VERSION` 提一版。下一次开库时
`db.migrate()` 会 DROP `db.REBUILD_TABLES` 里那几张表（messages / cursors / turns /
queue_state）再按当前模型重建，并把新版本号记进 `meta`。

不清空的只有配置与记账表，这也是这套口径存在的理由：

- `roles` / `llm_profiles` / `groups` —— 配置与密钥。跟着丢就得逐个重录网关地址与
  token、重排组合名单。加字段时 `_add_missing_columns` 会自动 `ALTER TABLE ADD COLUMN`
  补列（所以非主键列必须带 `server_default`，否则 SQLite 不给存量表加非空列——
  这种补不上的列会直接报错，不静默跳过）；新表由 `create_all` 兜出来（groups 就是
  这么加的，没提版本、没动老数据）。
- `meta` —— `schema_version` 等记账在这里（结构版本对照、角色缓存版本、调度器心跳）。

主键改动补不了列，只能靠提版本走重建；想让某张表的数据活下来，就得自己写一段一次性的
搬迁代码——预发布阶段不值得，真到要保历史那天再说。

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
| `LOVELESS_HEARTBEAT_MIN` | 0 | >0 时值班角色每隔 N 分钟被唤醒自查（心跳） |
| `LOVELESS_RETRY_COOLDOWN` | 120 | 彻底失败后的补跑间隔（有 429 提示时以提示为准） |
| `LOVELESS_DATA_DIR` | .loveless | SQLite（含角色表与密钥）与会话水位 |
| `LOVELESS_DEFAULT_MODEL` / `LOVELESS_DEFAULT_EFFORT` | 空 / medium | 最终兜底：角色和所选大模型配置都没填 `effort` 时才用；模型全留空则不给 claude 注入 `--model`，由它自己的配置决定（不设写死的模型名，模型一律手动输入） |
| `LOVELESS_PROBE_TIMEOUT` | 20 | 连通性测试打上游 `/v1/messages` 的超时（秒） |
| `LOVELESS_PROBE_INSECURE` | 空 | 设 1 跳过 TLS 校验，自建网关用自签证书时才需要 |

角色的 `base_url` / `auth_token` / `api_key` 不在 `.env` 里配——每角色的在前端角色页或
`loveless add --base-url/--token/--api-key` 里（`--llm <配置名>` 顺带选跟随哪条大模型配置，
留空 = 系统默认那条），多条具名配置本身在前端「角色包」页顶上的「大模型配置」卡片
（或 `/api/llm-profiles`：GET/POST 列表与新建、PUT/DELETE `/{id}`、POST `/{id}/default`、
POST `/{id}/probe`），都落 SQLite。
角色没配的网关字段先跟随所选配置，所选配置也没配才由 `claude` 自己决定上游。
