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

export interface Role {
  name: string
  prompt: string
  model: string
  effort: string
  permission_mode: string
  wake_on: '@me' | '*' | 'off'
  auto_start: boolean
  allowed_tools: string[]
  mcp_config: string
  plugin_dirs: string[]
  max_turns: number
  cursor_seen?: boolean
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
  raw_state: string
  detail: string
  read_seq: number
  unread: number
  has_cursor: boolean
  last_spoke: string
  first_unread_ts: string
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
