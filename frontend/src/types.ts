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

export interface Status {
  room: string
  concurrency: number
  max_chain: number
  heartbeat_min: number
  turn_timeout: number
  work_dir: string
  roles: Pick<Role, 'name' | 'model' | 'wake_on' | 'auto_start'>[]
  running: Turn[]
  totals: { turns: number; cost_usd: number; messages: number }
  cursors: Record<string, string>
}

export interface WorkFile {
  path: string
  size: number
  mtime: string
}
