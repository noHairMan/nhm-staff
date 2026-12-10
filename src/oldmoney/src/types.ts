export interface Meta {
  turn_id?: string
  cost_usd?: number
  mentions?: string[]
  chain?: number
  human?: boolean
  model?: string
  role?: string
}

export interface Message {
  id: string
  room: string
  sender: string
  kind: 'msg' | 'sys' | 'error'
  body: string
  meta: Meta
  ts: string
  seq: number
}

// 读方向的角色视图 = 后端 roles.public_dict()：20 个键 + 列表接口附加的 cursor_seen。
// 密钥**永不**出现在这里，只有「配没配 + 尾 4 位」两个展示字段；别在这里加 auth_token /
// api_key 原文（要写给后端就用下面的 RolePatch）。
export type WakeOn = '@me' | '*' | 'off'

// 库里 memory 是字符串，'on' 才算开（后端 remembers() 还兼容 true/yes/1），所以不能当布尔用。
export interface Role {
  name: string
  prompt: string
  goal: string
  backstory: string
  model: string
  effort: string
  permission_mode: string
  allowed_tools: string[]
  mcp_config: string
  plugin_dirs: string[]
  auto_start: boolean
  wake_on: WakeOn
  max_turns: number
  memory: string
  base_url: string
  // 选用的系统级大模型配置（llm_profiles 的 id）：0 = 跟随系统默认那条；指向的 id 已删
  // 也由后端回落默认。选择与直配并存——角色自己填的字段仍逐字段覆盖所选配置。
  llm_profile_id: number
  auth_token_set: boolean
  auth_token_hint: string
  api_key_set: boolean
  api_key_hint: string
  cursor_seen?: boolean
}

// PUT /api/roles/{name} 与 POST /api/roles/probe 的请求体。
// 三态语义与后端 merge_update 逐字对应：**字段不传（undefined）= 保持原值，传 "" = 清空，
// 传非空 = 覆盖**。密钥只有写方向存在，回填界面时务必按这三态区分「没动」和「清空了」。
export interface RolePatch {
  prompt?: string
  goal?: string
  backstory?: string
  model?: string
  effort?: string
  permission_mode?: string
  allowed_tools?: string[]
  mcp_config?: string
  plugin_dirs?: string[]
  auto_start?: boolean
  wake_on?: WakeOn
  max_turns?: number
  memory?: string
  base_url?: string
  auth_token?: string
  api_key?: string
  // 数字走「等值 = 无操作」，没有密钥那种「不传 = 保持」的顾虑；ge=0 由后端再拦一次。
  llm_profile_id?: number
}

// 一条系统级大模型配置的对外视图（GET /api/llm-profiles）：密钥只回「配没配 + 尾 4 位」，
// 原文永不出现（与 Role 同一条规矩）。角色通过 llm_profile_id 选其中一条。
export interface LLMProfilePublic {
  id: number
  name: string
  is_default: boolean
  model: string
  effort: string
  base_url: string
  auth_token_set: boolean
  auth_token_hint: string
  api_key_set: boolean
  api_key_hint: string
  updated: string
}

// POST/PUT /api/llm-profiles 与 POST /api/llm-profiles/{id}/probe 的请求体，
// 三态与 RolePatch 一致：不传（undefined）= 保持原值，传 "" = 清空，传非空 = 覆盖。
// name 新建时必填（缺失 400），更新时传空串会被拒（400）。
export interface LLMProfilePatch {
  name?: string
  model?: string
  effort?: string
  base_url?: string
  auth_token?: string
  api_key?: string
}

// GET /api/llm-profiles 的响应体。
export interface LLMProfileList {
  profiles: LLMProfilePublic[]
}

// 一个组合 = 一条独立群聊（组合名即房间名，不可改）+ 一份可复用角色的成员名单。
// 同一角色可以进任意多个组合；成员名允许暂时悬空（后端按「成员 ∩ 现存角色」过滤）。
export interface Group {
  name: string
  members: string[]
  note: string
  updated: string
}

// PUT /api/groups/{name} 的请求体：members 整表覆盖（勾选框整组提交），
// 不传 = 保持原值。清洗在后端 _clean_members 一处。
export interface GroupPatch {
  members?: string[]
  note?: string
}

// stage 取值：ok | limited | auth | model | http | tls | timeout | dns | connect | invalid | cli
// （open union：后端加新阶段时前端不至于编译不过，渲染处按未知值兜底原样显示）
export interface ProbeResult {
  ok: boolean
  stage: string
  status: number | null
  latency_ms: number
  detail: string
  checked_at: string
  probed: { name: string; model: string; base_url: string; has_auth: boolean }
}

export interface Turn {
  id: string
  room: string
  who: string
  state: 'running' | 'done' | 'failed' | 'timeout'
  trigger: string
  session_id: string
  cost_usd: number
  error: string
  started_at: string
  ended_at: string
}

export interface Member {
  name: string
  status: 'working' | 'queued' | 'cooldown' | 'waiting' | 'idle' | 'offline' | 'unknown'
  detail: string
  read_seq: number
  unread: number
  has_cursor: boolean
  last_spoke: string
}

export interface Status {
  room: string
  concurrency: number
  max_chain: number
  heartbeat_min: number
  turn_timeout: number
  work_dir: string
  members: Member[]
  supervisor_live: boolean
  supervisor_age: number | null
  latest_seq: number
  running: Turn[]
  totals: { turns: number; cost_usd: number; messages: number }
}

export interface WorkFile {
  path: string
  size: number
  mtime: string
}
