import type { Group, GroupPatch, LLMProfileList, LLMProfilePatch, LLMProfilePublic, Message,
  ProbeResult, Role, RolePatch, Status, WorkFile } from '../types'

// 后端地址：dev 走 vite 代理（BASE 留空即可），生产单独部署前端时设 .env 的 LOVELESS_API_ORIGIN。
// 该变量由 vite.config.ts 的 define 注入成 __API_ORIGIN__ 常量——前端不直接读 LOVELESS_*，
// 这样只有这一个值进 bundle，其余应用配置与 ANTHROPIC_* 不会被打进静态产物。
const BASE = (typeof __API_ORIGIN__ === 'string' ? __API_ORIGIN__ : '')

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetch(BASE + path, {
    headers: { 'Content-Type': 'application/json' },
    ...init,
  })
  if (!r.ok) {
    const detail = await r.text().catch(() => '')
    throw new Error(`${r.status} ${detail.slice(0, 200)}`)
  }
  return r.json() as Promise<T>
}

export const api = {
  // 组合（房间 + 成员名单）：room 参数缺省时后端走默认组合。
  groups: () => req<{ ok: boolean; groups: Group[] }>('/api/groups'),
  createGroup: (name: string, members: string[], note = '') =>
    req<{ ok: boolean; name: string }>('/api/groups', {
      method: 'POST',
      body: JSON.stringify({ name, members, note }),
    }),
  updateGroup: (name: string, body: GroupPatch) =>
    req<{ ok: boolean; name: string }>(`/api/groups/${encodeURIComponent(name)}`, {
      method: 'PUT',
      body: JSON.stringify(body),
    }),
  deleteGroup: (name: string) =>
    req<{ ok: boolean; name: string }>(`/api/groups/${encodeURIComponent(name)}`, { method: 'DELETE' }),
  messages: (after?: string, room?: string) =>
    req<{ ok: boolean; room: string; messages: Message[]; latest: string | null }>(
      `/api/messages?limit=200${after ? `&after=${after}` : ''}${room ? `&room=${encodeURIComponent(room)}` : ''}`,
    ),
  say: (text: string, room?: string) =>
    req<{ ok: boolean; id: string; mentions: string[] }>('/api/say', {
      method: 'POST',
      body: JSON.stringify({ text, sender: '管理员', room: room ?? null }),
    }),
  status: (room?: string) =>
    req<Status & { ok: boolean }>(`/api/status${room ? `?room=${encodeURIComponent(room)}` : ''}`),
  roles: () => req<{ ok: boolean; roles: Role[] }>('/api/roles'),
  // body 用 RolePatch 而不是 Role：读视图里的 auth_token_set/_hint 是只读的，
  // 原样 PUT 回去会被后端当未知键丢掉，密钥该不该改只有「传不传这个键」说了算。
  saveRole: (name: string, body: RolePatch) =>
    req<{ ok: boolean; name: string }>(`/api/roles/${encodeURIComponent(name)}`, {
      method: 'PUT',
      body: JSON.stringify(body),
    }),
  deleteRole: (name: string) =>
    req<{ ok: boolean; name: string }>(`/api/roles/${encodeURIComponent(name)}`, { method: 'DELETE' }),
  // 连通性测试用「表单当前值」测，不落库；name 为空或库里没这个名，后端就按 body 拼临时角色去测。
  probeRole: (body: RolePatch & { name?: string }) =>
    req<ProbeResult>('/api/roles/probe', { method: 'POST', body: JSON.stringify(body) }),
  // 大模型配置（llm_profiles，可以有多条）：角色通过 llm_profile_id 选一条，0 = 默认那条。
  // PUT 三态与 saveRole 一致：不传 = 保持，"" = 清空，非空 = 覆盖；探针把「表单当前值 +
  // 库里已存值」拼起来测，一个字节都不落库。
  llmProfiles: () => req<LLMProfileList>('/api/llm-profiles'),
  createLLMProfile: (body: LLMProfilePatch) =>
    req<LLMProfilePublic>('/api/llm-profiles', { method: 'POST', body: JSON.stringify(body) }),
  updateLLMProfile: (pid: number, body: LLMProfilePatch) =>
    req<LLMProfilePublic>('/api/llm-profiles/' + pid, { method: 'PUT', body: JSON.stringify(body) }),
  deleteLLMProfile: (pid: number) =>
    req<{ ok: boolean }>('/api/llm-profiles/' + pid, { method: 'DELETE' }),
  setDefaultLLMProfile: (pid: number) =>
    req<LLMProfilePublic>('/api/llm-profiles/' + pid + '/default', { method: 'POST' }),
  probeLLMProfile: (pid: number, body: LLMProfilePatch) =>
    req<ProbeResult>('/api/llm-profiles/' + pid + '/probe', { method: 'POST', body: JSON.stringify(body) }),
  wake: (name?: string, note?: string, room?: string) => {
    const q = new URLSearchParams()
    if (name) q.set('name', name)
    if (note) q.set('note', note)
    if (room) q.set('room', room)
    const qs = q.toString()
    return req<{ ok: boolean; targets: string[] }>(`/api/wake${qs ? `?${qs}` : ''}`, { method: 'POST' })
  },
  workdir: () => req<{ ok: boolean; root: string; files: WorkFile[] }>('/api/workdir'),
}

/** SSE 增量；后端挂了会自动重连，失败时调用方回退到轮询。room = 订阅哪个组合。 */
export function subscribe(
  onMessage: (m: Message) => void,
  onDown: () => void,
  onSync: () => void,
  room?: string,
): () => void {
  let es: EventSource | null = null
  let stopped = false

  const open = () => {
    if (stopped) return
    es = new EventSource(BASE + `/api/stream${room ? `?room=${encodeURIComponent(room)}` : ''}`)
    es.addEventListener('msg', (e) => onMessage(JSON.parse((e as MessageEvent).data)))
    es.addEventListener('hello', () => {
      onSync()       // 连接/重连成功 → 调用方标记在线并补差（断线窗口消息不会自动推送）
    })
    es.onerror = () => {
      es?.close()
      onDown()       // 断线 → 标记离线，轮询兜底接管
      if (!stopped) setTimeout(open, 3000)
    }
  }
  open()
  return () => {
    stopped = true
    es?.close()
  }
}
