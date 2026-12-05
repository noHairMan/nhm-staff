import type { Message, Role, Status, Turn, WorkFile } from '../types'

// 开发时由 vite 代理到 FastAPI；生产可设 NHM_API_ORIGIN 指向后端地址
const BASE = (import.meta.env.VITE_API_ORIGIN as string | undefined) ?? ''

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
  messages: (after?: string) =>
    req<{ ok: boolean; room: string; messages: Message[]; latest: string | null }>(
      `/api/messages?limit=200${after ? `&after=${after}` : ''}`,
    ),
  say: (text: string) =>
    req<{ ok: boolean; id: string; mentions: string[] }>('/api/say', {
      method: 'POST',
      body: JSON.stringify({ text, sender: '老板' }),
    }),
  status: () => req<Status & { ok: boolean }>('/api/status'),
  turns: () => req<{ ok: boolean; turns: Turn[] }>('/api/turns?limit=40'),
  roles: () => req<{ ok: boolean; roles: Role[] }>('/api/roles'),
  saveRole: (name: string, body: Partial<Role>) =>
    req<{ ok: boolean; path: string }>(`/api/roles/${encodeURIComponent(name)}`, {
      method: 'PUT',
      body: JSON.stringify(body),
    }),
  deleteRole: (name: string) =>
    req<{ ok: boolean }>(`/api/roles/${encodeURIComponent(name)}`, { method: 'DELETE' }),
  wake: (name?: string, note?: string) => {
    const q = new URLSearchParams()
    if (name) q.set('name', name)
    if (note) q.set('note', note)
    const qs = q.toString()
    return req<{ ok: boolean; targets: string[] }>(`/api/wake${qs ? `?${qs}` : ''}`, { method: 'POST' })
  },
  workdir: () => req<{ ok: boolean; root: string; files: WorkFile[] }>('/api/workdir'),
}

/** SSE 增量；后端挂了会自动重连，失败时调用方回退到轮询。 */
export function subscribe(
  onMessage: (m: Message) => void,
  onDown: () => void,
  onSync: () => void,
): () => void {
  let es: EventSource | null = null
  let stopped = false

  const open = () => {
    if (stopped) return
    es = new EventSource(BASE + '/api/stream')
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
