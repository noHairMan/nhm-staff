<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { api } from '../api/client'
import type { LLMProfilePatch, LLMProfilePublic, ProbeResult, Role, RolePatch } from '../types'

// 模型/思考强度只是「常用提示」，不是枚举：角色现在可以对接自己的网关，
// 模型名由网关侧定义，所以用 input + datalist，别把可选项写死成唯一答案。
const MODEL_PRESETS = ['Fast', 'Efficient', 'Ultimate', 'Auto', 'Cantus']
const EFFORT_PRESETS = ['low', 'medium', 'high', 'xhigh']

const STAGE_TEXT: Record<string, string> = {
  ok: '网关与密钥可用',
  limited: '可用，但当前限流',
  auth: '密钥被拒',
  model: '路径或模型名不对',
  http: '网关返回异常',
  tls: 'TLS 证书校验失败',
  timeout: '超时',
  dns: '域名解析失败',
  connect: '连不上网关',
  invalid: '配置不完整',
}

// toast 统一出口：每次弹都重置 4 秒计时器。旧代码只在挂载时排过一次 setTimeout，
// 挂载 4 秒之后的任何 toast 都没有自己的消失计时器，会一直钉在屏幕上。
const toast = ref('')
const bad = ref(false)
let toastTimer = 0
function showToast(msg: string, isBad = false) {
  toast.value = msg
  bad.value = isBad
  clearTimeout(toastTimer)
  toastTimer = window.setTimeout(() => (toast.value = ''), 4000)
}

// 编辑态 = 读视图 + 两个只写不读的密钥草稿（后端永不回传原文，所以初值只能是空）。
interface Form extends Role {
  auth_token: string
  api_key: string
}

const roles = ref<Role[]>([])
const editing = ref<Form | null>(null)
const isNew = ref(false)
const saving = ref(false)

// 密钥三态：草稿空 + 没点清除 => body 里干脆不带这个键（保持原值）；
// 点了清除 => 传 ""；敲了字 => 传新值。搞错就会把已存密钥误清空。
const tokenCleared = ref(false)
const keyCleared = ref(false)

const toolsText = ref('')
const pluginText = ref('')

const probing = ref(false)
const probe = ref<ProbeResult | null>(null)

const blank = (): Form => ({
  name: '',
  prompt: '',
  goal: '',
  backstory: '',
  // model / effort 留空 = 跟随所选的大模型配置（下面的下拉再选哪条；默认跟随系统默认那条），
  // 别在前端写死 'Fast'：那会把「跟随配置」顶成一份写死的旧值，配置就再也管不到这个角色。
  model: '',
  effort: '',
  permission_mode: 'acceptEdits',
  wake_on: '@me',
  auto_start: true,
  allowed_tools: ['Read', 'Write', 'Edit', 'Glob', 'Grep', 'Bash'],
  mcp_config: '',
  plugin_dirs: [],
  max_turns: 0,
  memory: '',
  base_url: '',
  // 新建默认跟随系统默认那条配置；编辑时从角色读视图原样带过来。
  llm_profile_id: 0,
  auth_token_set: false,
  auth_token_hint: '',
  api_key_set: false,
  api_key_hint: '',
  auth_token: '',
  api_key: '',
})

// 后端 remembers() 认 'on'/'true'/'yes'/'1'，库里是字符串，别按 'on' 硬比。
const isOn = (v?: string) => ['on', 'true', 'yes', '1'].includes((v || '').trim().toLowerCase())

const memoryOn = computed({
  get: () => isOn(editing.value?.memory),
  set: (v: boolean) => {
    if (editing.value) editing.value.memory = v ? 'on' : ''
  },
})

// base_url 后端会清洗（去尾斜杠），非 http(s):// 直接 400；这里提前挡一下，省一次往返。
const baseUrlBad = computed(() => {
  const u = (editing.value?.base_url || '').trim()
  return !!u && !/^https?:\/\/\S{2,}$/i.test(u)
})

const hasOwnKey = computed(() => {
  const r = editing.value
  if (!r) return false
  return !!(r.auth_token.trim() || r.api_key.trim() ||
    (r.auth_token_set && !tokenCleared.value) || (r.api_key_set && !keyCleared.value))
})

async function load() {
  try {
    roles.value = (await api.roles()).roles
  } catch (e) {
    showToast(`读取失败：${(e as Error).message}`, true)
  }
}

// ---------------------------------------------------------------- 大模型配置（可多条）
// 系统里可以有多条命名配置（llm_profiles 表），角色通过 llm_profile_id 选一条，0 = 默认那条。
// 角色自己填的字段仍逐字段覆盖所选配置——选择与直配并存，解析链只有后端 effective_llm 一份。

const profiles = ref<LLMProfilePublic[]>([])
const pfOpen = ref(false)
const pfEditId = ref(0)      // 0 = 新建；>0 = 正在编辑这条配置
const pfSaving = ref(false)
// 探针 busy 按「目标」拆开：pfProbingId 管列表行（知道是哪一行在测），pfProbing 管
// 编辑表单里那一颗。pfBusy 是两者的合成，全局同时只放行一个探针（后端对同一条配置
// 本来也只让测一个），但按钮文案只亮在真正在测的那颗上。
const pfProbing = ref(false)
const pfProbingId = ref<number | null>(null)
const pfBusy = computed(() => pfProbing.value || pfProbingId.value !== null)
// 探针结果按出处分开挂：行内结果跟着行走（表单开关都不影响它），编辑态结果跟着抽屉走。
const pfRowProbe = ref<{ id: number; res: ProbeResult } | null>(null)
const pfEditProbe = ref<ProbeResult | null>(null)
// 编辑态只带可写字段；密钥是只写不读的草稿，初值只能是空。
const pfForm = ref({ name: '', model: '', effort: '', base_url: '', auth_token: '', api_key: '' })
// 正在编辑的那条的库值：密钥占位与「清除」按钮的显隐要它（新建时为 null）。
const pfStored = ref<LLMProfilePublic | null>(null)
// 密钥三态：草稿空 + 没点清除 => body 里不带这个键（保持原值）；点了清除 => 传 ""；敲了字 => 传新值。
const pfCleared = ref({ token: false, key: false })
// 探针的三态纪律：用户没动过的字段干脆不传（保持库值），探的才是「保存后会是什么」。
const pfDirty = ref({ name: false, model: false, effort: false, base_url: false })

// 系统默认那条：角色下拉的「跟随系统默认」要带上它的名字，兜底提示也要指名道姓。
const defaultProfile = computed(() => profiles.value.find((p) => p.is_default) || null)

// 角色编辑器当前生效的配置：llm_profile_id=0 或指向已删的 id 都回落默认那条
// （与后端 effective_llm 的回落顺序一致），占位文案照它说才不骗人。
const editingProfile = computed<LLMProfilePublic | null>(() => {
  const r = editing.value
  if (!r) return null
  if (!r.llm_profile_id) return defaultProfile.value
  return profiles.value.find((p) => p.id === r.llm_profile_id) || defaultProfile.value
})

// 所选配置带没带密钥 / 网关（角色自己没填密钥时的兜底口径）。
const editingHasAuth = computed(() =>
  !!(editingProfile.value && (editingProfile.value.auth_token_set || editingProfile.value.api_key_set)))
const editingHasGateway = computed(() => {
  const p = editingProfile.value
  return !!(p && (p.base_url || p.auth_token_set || p.api_key_set))
})

const pfBaseUrlBad = computed(() => {
  const u = pfForm.value.base_url.trim()
  return !!u && !/^https?:\/\/\S{2,}$/i.test(u)
})

async function loadProfiles() {
  try {
    profiles.value = (await api.llmProfiles()).profiles
    // 打开中的角色编辑器若正指着刚被删掉的那条：后端已把角色挪回 0、列表也重载了，
    // 表单快照必须跟着回落——否则下拉没有任何 option 匹配渲染成空白，不改任何东西
    // 点保存会原样带上旧 id，被后端的存在性校验 400 挡下。
    const r = editing.value
    if (r && r.llm_profile_id && !profiles.value.some((p) => p.id === r.llm_profile_id)) {
      r.llm_profile_id = 0
    }
  } catch (e) {
    showToast(`大模型配置读取失败：${(e as Error).message}`)
  }
}

function openPfNew() {
  pfEditId.value = 0
  pfStored.value = null
  pfOpen.value = true
  pfEditProbe.value = null
  pfCleared.value = { token: false, key: false }
  pfDirty.value = { name: false, model: false, effort: false, base_url: false }
  pfForm.value = { name: '', model: '', effort: '', base_url: '', auth_token: '', api_key: '' }
  focusIntoDrawer()
}

function editProfile(p: LLMProfilePublic) {
  pfEditId.value = p.id
  pfStored.value = p
  pfOpen.value = true
  pfEditProbe.value = null
  pfCleared.value = { token: false, key: false }
  pfDirty.value = { name: false, model: false, effort: false, base_url: false }
  pfForm.value = { name: p.name, model: p.model, effort: p.effort, base_url: p.base_url, auth_token: '', api_key: '' }
  focusIntoDrawer()
}

function closePf() {
  pfOpen.value = false
  pfEditProbe.value = null
  giveFocusBack()
}

// 新建没有「保持原值」可言：表单里有什么就存什么。名字必填由保存按钮禁用兜一道，
// 后端对缺名字还会再拦一次 400。
function pfCreateBody(): LLMProfilePatch {
  const f = pfForm.value
  const body: LLMProfilePatch = {
    name: f.name.trim(),
    model: f.model.trim(),
    effort: f.effort.trim(),
    base_url: f.base_url.trim(),
  }
  const token = f.auth_token.trim()
  if (token) body.auth_token = token
  const key = f.api_key.trim()
  if (key) body.api_key = key
  return body
}

// PUT 和探针共用这一份 body：探针测的就是「这么保存下去会是什么结果」。
// 没动过的字段不传（保持库值）；密钥仍按三态：敲了字 = 覆盖，点了清除 = 清空，否则不带键。
function pfBody(): LLMProfilePatch {
  const f = pfForm.value
  const body: LLMProfilePatch = {}
  if (pfDirty.value.name) body.name = f.name.trim()
  if (pfDirty.value.model) body.model = f.model.trim()
  if (pfDirty.value.effort) body.effort = f.effort.trim()
  if (pfDirty.value.base_url) body.base_url = f.base_url.trim()
  const token = f.auth_token.trim()
  if (token) body.auth_token = token
  else if (pfCleared.value.token) body.auth_token = ''
  const key = f.api_key.trim()
  if (key) body.api_key = key
  else if (pfCleared.value.key) body.api_key = ''
  return body
}

async function saveProfile() {
  if (pfBaseUrlBad.value || !pfForm.value.name.trim()) return
  pfSaving.value = true
  try {
    if (pfEditId.value) {
      const p = await api.updateLLMProfile(pfEditId.value, pfBody())
      showToast(`配置已保存：${p.name}`)
      await loadProfiles()
      closePf()
    } else {
      const p = await api.createLLMProfile(pfCreateBody())
      await loadProfiles()
      closePf()
      showToast(`配置已新建：${p.name}，正在测试连通性…`)
      await probeRow(p)       // 新建态没有 pid 可探：先落库拿到 id，再按库值探
    }
  } catch (e) {
    showToast(`保存失败：${(e as Error).message}`, true)   // 重名 / 缺名等 400 文案在这里透出
  } finally {
    pfSaving.value = false
  }
}

// 编辑态探针：探「这份表单保存后会是什么」，body 按 pfBody 的三态只带动过的字段。
async function probeEditing() {
  if (!pfEditId.value || pfBusy.value || pfBaseUrlBad.value) return
  pfProbing.value = true
  pfEditProbe.value = null
  try {
    pfEditProbe.value = await api.probeLLMProfile(pfEditId.value, pfBody())
  } catch (e) {
    pfEditProbe.value = failPfProbe((e as Error).message)
  } finally {
    pfProbing.value = false
  }
}

// 行内探针 / 新建后的「保存并测试」：探的是库里已存的值（body 全不传 = 全保持）。
// 后端同一条配置同时只让测一个，撞上了会直接回失败文案，这里只管把它显示出来。
async function probeRow(p: LLMProfilePublic) {
  if (pfBusy.value) return
  pfProbingId.value = p.id
  pfRowProbe.value = null
  try {
    pfRowProbe.value = { id: p.id, res: await api.probeLLMProfile(p.id, {}) }
  } catch (e) {
    pfRowProbe.value = { id: p.id, res: failPfProbe((e as Error).message, p) }
  } finally {
    pfProbingId.value = null
  }
}

// 配置卡片自己的失败摘要。别复用 failProbe——它读角色编辑器，而配置卡片与角色编辑器
// 互不互斥，会把角色表单里的值当成配置探测的摘要。行内测试按库值取（表单可能没开），
// 编辑态按表单取（表单才是「保存后会是什么」的那份值）。
function failPfProbe(msg: string, row?: LLMProfilePublic): ProbeResult {
  const f = pfForm.value
  const hasKey = row
    ? (row.auth_token_set || row.api_key_set)
    : !!(f.auth_token.trim() || f.api_key.trim() ||
      (pfStored.value?.auth_token_set && !pfCleared.value.token) ||
      (pfStored.value?.api_key_set && !pfCleared.value.key))
  return {
    ok: false, stage: 'invalid', status: null, latency_ms: 0,
    detail: `测试请求没发出去：${msg}`,
    checked_at: new Date().toISOString(),
    probed: {
      name: row?.name || f.name.trim() || '(新配置)',
      model: row ? row.model : f.model.trim(),
      base_url: row ? row.base_url : f.base_url.trim(),
      has_auth: hasKey,
    },
  }
}

// 探针框的档位：限流其实是通的，渲染成黄铜别渲染成失败。
function probeCls(p: ProbeResult) {
  if (p.stage === 'limited') return 'warn'
  return p.ok ? 'good' : 'bad'
}
function probeLabel(p: ProbeResult) {
  return STAGE_TEXT[p.stage] || (p.ok ? `通（${p.stage}）` : `不通（${p.stage}）`)
}

// 配置自己的密钥字段就是这条配置的最终值（继承只有 配置→角色 一层），不能再说「跟随系统」
// ——那是自指：留空的最终语义是交给 claude 自己已有的配置（与「清除」后的警告同一口径）。
function pfSecretHint(set: boolean, hint: string) {
  return set ? `已配置 ····${hint}（留空保持不变）` : '留空 = 用 claude 已有的配置'
}

function clearPf(which: 'token' | 'key') {
  if (which === 'token') {
    pfCleared.value.token = !pfCleared.value.token
    if (pfCleared.value.token) pfForm.value.auth_token = ''
  } else {
    pfCleared.value.key = !pfCleared.value.key
    if (pfCleared.value.key) pfForm.value.api_key = ''
  }
}

async function setDefaultPf(p: LLMProfilePublic) {
  try {
    await api.setDefaultLLMProfile(p.id)
    showToast(`系统默认已切换为：${p.name}`)
    await loadProfiles()
  } catch (e) {
    showToast(`切换默认失败：${(e as Error).message}`, true)
  }
}

// 删除走行内两步确认，不再弹原生 confirm：第一下只进入待确认态（按钮变红），
// 3 秒内不再点就还原；Esc 也能还原。真正的删除只在第二下发生。
const armPf = ref(0)      // 待确认删除的配置 id，0 = 无
const armRole = ref('')   // 待确认删除的角色名，'' = 无
let armTimer = 0
function armDel(kind: 'pf' | 'role', key: number | string) {
  clearTimeout(armTimer)
  armTimer = window.setTimeout(disarm, 3000)
  if (kind === 'pf') {
    armPf.value = key as number
    armRole.value = ''
  } else {
    armRole.value = key as string
    armPf.value = 0
  }
}
function disarm() {
  clearTimeout(armTimer)
  armTimer = 0
  armPf.value = 0
  armRole.value = ''
}

async function delProfile(p: LLMProfilePublic) {
  if (armPf.value !== p.id) {
    armDel('pf', p.id)
    return
  }
  disarm()
  try {
    await api.deleteLLMProfile(p.id)
    if (pfRowProbe.value?.id === p.id) pfRowProbe.value = null  // 挂在这行下面的测试结果别再替它说话
    if (pfEditId.value === p.id) closePf()      // 正在编辑的那条被删了，表单别再留着
    // 后端把引用它的角色挪回了 0，角色列表不重读的话「配置=」列还会挂着旧名字
    await Promise.all([loadProfiles(), load()])
  } catch (e) {
    showToast(`删除失败：${(e as Error).message}`, true)
  }
}

// 配置行的网关徽标口径：三件套配了任意一件就算「已配」。
function pfHasGateway(p: LLMProfilePublic): boolean {
  return !!(p.base_url || p.auth_token_set || p.api_key_set)
}

// 角色列表行的「配置=」：0 = 默认；指向的 id 查不到显示「已删（跟随默认）」——后端解析链
// 会兜底默认那条，这里只是把「名字已经查不到」如实说出来。
function profileName(r: Role): string {
  if (!r.llm_profile_id) return '默认'
  const p = profiles.value.find((x) => x.id === r.llm_profile_id)
  return p ? p.name : '已删（跟随默认）'
}

// 身份色相：按名字哈希取 0~7，头像与角色卡挂 .hue-N 后统一吃 --id。
const hueOf = (name: string) => [...name].reduce((h, c) => (h * 31 + c.charCodeAt(0)) >>> 0, 0) % 8

function startEdit(form: Form) {
  editing.value = form
  tokenCleared.value = false
  keyCleared.value = false
  probe.value = null
  toolsText.value = form.allowed_tools.join(', ')
  pluginText.value = form.plugin_dirs.join(', ')
  focusIntoDrawer()
}

function open(r: Role) {
  isNew.value = false
  startEdit({
    ...r, allowed_tools: [...r.allowed_tools], plugin_dirs: [...r.plugin_dirs],
    auth_token: '', api_key: '',
  })
}

function create() {
  isNew.value = true
  startEdit(blank())
}

// 抽屉是 overlay：打开时把焦点挪进第一个可用的输入框（好直接打字），
// 关闭时把焦点还给触发按钮，键盘用户不会「丢位置」。
let lastFocus: HTMLElement | null = null
function focusIntoDrawer() {
  lastFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null
  nextTick(() => {
    const el = document.querySelector<HTMLElement>(
      '.drawer input:not(:disabled), .drawer select, .drawer textarea')
    el?.focus()
  })
}
function giveFocusBack() {
  lastFocus?.focus()
  lastFocus = null
}

function closeEditor() {
  editing.value = null
  giveFocusBack()
}

function secretHint(set: boolean, hint: string) {
  // 留空的语义只讲用户关心的结果：这一项不单独设，跟随所选的大模型配置（选择与直配并存，
  // 逐字段覆盖；所选配置也没配才轮到 claude 自己已有的配置）。别在界面上讲实现细节。
  return set ? `已配置 ····${hint}（留空保持不变）` : '留空 = 跟随所选大模型配置'
}

function clearSecret(which: 'token' | 'key') {
  const r = editing.value
  if (!r) return
  if (which === 'token') {
    tokenCleared.value = !tokenCleared.value
    if (tokenCleared.value) r.auth_token = ''
  } else {
    keyCleared.value = !keyCleared.value
    if (keyCleared.value) r.api_key = ''
  }
}

// PUT 和探针共用这一份 body：探针测的就是「这么保存下去会是什么结果」。
function formBody(): RolePatch {
  const r = editing.value
  if (!r) return {}
  const body: RolePatch = {
    prompt: r.prompt,
    goal: r.goal.trim(),
    backstory: r.backstory,
    // model / effort 传 "" = 清空，角色改为跟随所选的大模型配置（后端解析链再兜 config 默认值）。
    model: r.model.trim(),
    effort: r.effort.trim(),
    permission_mode: r.permission_mode,
    wake_on: r.wake_on,
    allowed_tools: r.allowed_tools,
    mcp_config: r.mcp_config.trim(),
    plugin_dirs: r.plugin_dirs,
    auto_start: r.auto_start,
    max_turns: Number.isFinite(r.max_turns) ? Math.max(0, Math.trunc(r.max_turns)) : 0,
    memory: r.memory,
    base_url: r.base_url.trim(),
    // 数字直接传：等值 = 无操作，「不传 = 保持」的三态只为密钥/字符串字段保留。
    llm_profile_id: r.llm_profile_id,
  }
  const token = r.auth_token.trim()
  if (token) body.auth_token = token
  else if (tokenCleared.value) body.auth_token = ''
  const key = r.api_key.trim()
  if (key) body.api_key = key
  else if (keyCleared.value) body.api_key = ''
  return body
}

async function save() {
  const r = editing.value
  if (!r || baseUrlBad.value) return
  const name = r.name.trim()
  saving.value = true
  try {
    const res = await api.saveRole(name, formBody())
    showToast(`已存进本地库：${res.name || name}`)
    closeEditor()
    await load()
  } catch (e) {
    showToast(`保存失败：${(e as Error).message}`, true)
  } finally {
    saving.value = false
  }
}

function failProbe(msg: string): ProbeResult {
  const r = editing.value
  return {
    ok: false, stage: 'invalid', status: null, latency_ms: 0,
    detail: `测试请求没发出去：${msg}`,
    checked_at: new Date().toISOString(),
    probed: {
      name: r?.name.trim() || '',
      // 角色没自己填模型时，摘要照所选配置说（0/失效 id 已在 editingProfile 里回落默认）。
      model: r?.model.trim() || editingProfile.value?.model || '',
      base_url: (r?.base_url || '').trim(),
      has_auth: hasOwnKey.value || editingHasAuth.value,
    },
  }
}

async function runProbe() {
  if (!editing.value || probing.value) return
  probing.value = true
  probe.value = null
  try {
    probe.value = await api.probeRole({
      ...formBody(), name: editing.value.name.trim(),
    })
  } catch (e) {
    probe.value = failProbe((e as Error).message)
  } finally {
    probing.value = false
  }
}

// 后端给的是 UTC ISO，直接截字符串会在东八区少显示 8 小时。
function fmtTime(iso: string) {
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleTimeString()
}

async function del(r: Role) {
  if (armRole.value !== r.name) {
    armDel('role', r.name)
    return
  }
  disarm()
  try {
    await api.deleteRole(r.name)
    if (editing.value?.name === r.name) closeEditor()
    await load()
  } catch (e) {
    showToast(`删除失败：${(e as Error).message}`, true)
  }
}

function editTools(r: Form) {
  r.allowed_tools = toolsText.value.split(/[,，]/).map((s) => s.trim()).filter(Boolean)
}
function editPlugins(r: Form) {
  r.plugin_dirs = pluginText.value.split(/[,，]/).map((s) => s.trim()).filter(Boolean)
}

function gwChip(r: Role) {
  if (!r.base_url && !r.auth_token_set && !r.api_key_set) return '未配独立上游'
  const parts: string[] = []
  if (r.base_url) parts.push('自建网关')
  if (r.auth_token_set) parts.push('Bearer')
  if (r.api_key_set) parts.push('x-api-key')
  return parts.join(' · ')
}

const hasGateway = (r: Role) => !!(r.base_url || r.auth_token_set || r.api_key_set)

// Esc 的出口按层级退：先关抽屉，都没开时才撤删除待确认态。
function onKeydown(e: KeyboardEvent) {
  if (e.key !== 'Escape') return
  if (editing.value) {
    closeEditor()
    return
  }
  if (pfOpen.value) {
    closePf()
    return
  }
  disarm()
}

onMounted(() => {
  load()
  loadProfiles()
  window.addEventListener('keydown', onKeydown)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown)
  clearTimeout(toastTimer)
  clearTimeout(armTimer)
})
</script>

<template>
  <div class="body">
    <div class="pane">
      <!-- 粘性页头：这页是什么一句话说清，新建入口钉在右上角，列表再长也够得着 -->
      <header class="page-head">
        <div style="min-width: 0">
          <div class="ph-title">角色包</div>
          <p class="note" style="margin: 2px 0 0">一个角色 = 系统提示词 + 模型/权限/工具 + 可选的独立上游网关，
            全部存本地库；保存后调度器下一次扫描即生效，不用重启。</p>
        </div>
        <span class="spacer" />
        <button class="btn" @click="create">新建角色</button>
      </header>

      <section class="card syscard">
        <h4>大模型配置
          <span class="spacer" />
          <button class="btn sec mini" @click="openPfNew">新建配置</button>
        </h4>
        <p class="note">可建多条命名配置给角色选；「默认」那条兜底没选配置（或所选已删除）的角色。
          角色自己填了的字段仍逐字段覆盖所选配置——选择与直配并存。</p>
        <div v-for="p in profiles" :key="p.id" class="pfrow">
          <div class="row">
            <b class="ellip" :title="p.name">{{ p.name }}</b>
            <span v-if="p.is_default" class="chip gold">默认</span>
            <span class="spacer" />
            <span v-if="armPf === p.id" class="warn">引用它的角色会自动改回跟随默认</span>
            <button v-if="!p.is_default" class="btn sec mini" @click="setDefaultPf(p)">设为默认</button>
            <button class="btn sec mini" @click="editProfile(p)">编辑</button>
            <button class="btn sec mini" :disabled="pfBusy" @click="probeRow(p)">
              {{ pfProbingId === p.id ? '测试中…' : '测试' }}</button>
            <button class="btn danger mini" :class="{ arm: armPf === p.id }" @click="delProfile(p)">
              {{ armPf === p.id ? '确认删除？' : '删除' }}</button>
          </div>
          <div class="row">
            <span class="chip mono">{{ p.model || '未配模型' }}</span>
            <span class="chip">{{ p.effort || '未配强度' }}</span>
            <span class="chip" :class="{ gw: pfHasGateway(p) }">
              {{ pfHasGateway(p) ? '已配网关' : '未配网关' }}</span>
            <span v-if="p.auth_token_set" class="chip dim">Bearer ····{{ p.auth_token_hint }}</span>
            <span v-if="p.api_key_set" class="chip dim">x-api-key ····{{ p.api_key_hint }}</span>
            <span v-if="p.updated" class="chip dim">更新于 {{ fmtTime(p.updated) }}</span>
          </div>
          <div v-if="p.base_url" class="note break-all" style="margin: 2px 0 0">{{ p.base_url }}</div>
          <!-- 行内测试结果跟着行走：表单开着关着都不影响它；「保存并测试」落库后结果也挂在这行 -->
          <div v-if="pfRowProbe && pfRowProbe.id === p.id" class="pfprobe">
            <span class="note">
              {{ fmtTime(pfRowProbe.res.checked_at) }} · {{ pfRowProbe.res.probed.base_url || '未配网关' }}</span>
            <div class="probe" :class="probeCls(pfRowProbe.res)">
              <div class="prow"><b>{{ probeLabel(pfRowProbe.res) }}</b><span class="pr">{{ pfRowProbe.res.latency_ms }} ms</span></div>
              <div class="pdet">{{ pfRowProbe.res.detail }}</div>
              <div class="pmeta">stage={{ pfRowProbe.res.stage }}<template v-if="pfRowProbe.res.status !== null">
                · HTTP {{ pfRowProbe.res.status }}</template> · 模型 {{ pfRowProbe.res.probed.model || '—' }}
                · 密钥 {{ pfRowProbe.res.probed.has_auth ? '已带上' : '未带' }}</div>
            </div>
          </div>
        </div>
        <p v-if="!profiles.length" class="note">还没有任何配置：点右上角「新建配置」建一条给角色选；不建也行，
          角色留空网关字段就直接用 <code>claude</code> 自己已有的配置。</p>
        <!-- 预设下拉放配置卡片里（它永远在 DOM）：放编辑抽屉内的话，抽屉一关，
             配置表单的 model/effort 输入就丢了 datalist -->
        <datalist id="model-presets"><option v-for="m in MODEL_PRESETS" :key="m" :value="m" /></datalist>
        <datalist id="effort-presets"><option v-for="m in EFFORT_PRESETS" :key="m" :value="m" /></datalist>
      </section>

      <div v-if="!roles.length" class="empty">
        还没有角色：点右上角的「新建角色」创建第一个 AI 员工。
      </div>
      <div v-else class="grid">
        <article v-for="r in roles" :key="r.name" class="card" :class="'hue-' + hueOf(r.name)">
          <h4>
            <span class="avatar">{{ r.name.slice(0, 1) }}</span>
            <span class="ellip" :title="r.name">{{ r.name }}</span>
            <span v-if="r.wake_on === '*'" class="chip gold">组长</span>
            <span class="spacer" />
            <button class="btn sec mini" @click="open(r)">编辑</button>
            <button class="btn danger mini" :class="{ arm: armRole === r.name }" @click="del(r)">
              {{ armRole === r.name ? '确认删除？' : '删除' }}</button>
          </h4>
          <p v-if="armRole === r.name" class="warn">只删本地库里的这一行，历史消息保留；再点一次「确认删除？」生效。</p>
          <div class="row">
            <span class="chip mono" :title="r.model || undefined">{{ r.model || '跟随配置' }}</span>
            <span class="chip">配置={{ profileName(r) }}</span>
            <span class="chip" :class="{ gw: hasGateway(r) }" :title="gwChip(r)">{{ gwChip(r) }}</span>
          </div>
          <div class="row">
            <span class="chip dim">{{ r.effort || '强度跟随配置' }}</span>
            <span class="chip dim">{{ r.permission_mode }}</span>
            <span class="chip dim">{{ r.allowed_tools.length }} 工具</span>
            <span v-if="!r.auto_start" class="chip dim">手动上岗</span>
            <span v-if="isOn(r.memory)" class="chip dim">长期记忆</span>
          </div>
          <div v-if="r.goal" class="goal ellip" :title="r.goal">{{ r.goal }}</div>
          <div class="text clamp-2" :title="r.prompt">{{ r.prompt.slice(0, 220) }}{{ r.prompt.length > 220 ? '…' : '' }}</div>
        </article>
      </div>
    </div>

    <!-- 配置编辑抽屉：遮罩 + 右侧滑入，窄屏也不被 media query 吞掉（overlay 不占布局） -->
    <div v-if="pfOpen" class="mask" @click="closePf" />
    <aside v-if="pfOpen" class="drawer" role="dialog" aria-labelledby="pf-drawer-title">
      <div class="drawer-head">
        <div id="pf-drawer-title" class="drawer-title ellip">
          {{ pfEditId ? `编辑配置：${pfStored?.name || ''}` : '新建配置' }}</div>
        <button class="btn sec mini" @click="closePf">关闭</button>
      </div>
      <div class="drawer-body">
        <h3>基本信息</h3>
        <div class="two">
          <div class="field">
            <label>名字（{{ pfEditId ? '可改名，全库唯一' : '必填，全库唯一' }}）</label>
            <input v-model="pfForm.name" @input="pfDirty.name = true" placeholder="如 主力网关 / 备用渠道" />
          </div>
          <div class="field">
            <label>模型（可留空）</label>
            <input v-model="pfForm.model" list="model-presets" @input="pfDirty.model = true"
                   placeholder="Fast / claude-sonnet-4-5" />
          </div>
        </div>
        <div class="two">
          <div class="field">
            <label>思考强度（可留空）</label>
            <input v-model="pfForm.effort" list="effort-presets" @input="pfDirty.effort = true"
                   placeholder="medium" />
          </div>
          <div class="field">
            <label>Base URL（可留空）</label>
            <input v-model="pfForm.base_url" autocomplete="off" @input="pfDirty.base_url = true"
                   placeholder="https://gateway:4443" />
            <p v-if="pfBaseUrlBad" class="warn">要用 http:// 或 https:// 开头，不能有空格，
              也不要把密钥写进网址（https://密钥@网关 这种一律拒收）。</p>
          </div>
        </div>
        <h3>上游密钥</h3>
        <div class="field">
          <div class="lb">
            <label>Auth Token（Bearer）</label>
            <button v-if="pfStored?.auth_token_set || pfCleared.token" class="btn sec mini"
                    @click="clearPf('token')">{{ pfCleared.token ? '撤销清除' : '清除' }}</button>
          </div>
          <input type="password" v-model="pfForm.auth_token" autocomplete="new-password"
                 @input="pfCleared.token = false"
                 :placeholder="pfSecretHint(!!pfStored?.auth_token_set, pfStored?.auth_token_hint || '')" />
          <p v-if="pfCleared.token" class="warn">保存后这条配置不再自带 Bearer，
            跟随它的角色改用 claude 已有的配置。</p>
        </div>
        <div class="field">
          <div class="lb">
            <label>API Key（x-api-key）</label>
            <button v-if="pfStored?.api_key_set || pfCleared.key" class="btn sec mini"
                    @click="clearPf('key')">{{ pfCleared.key ? '撤销清除' : '清除' }}</button>
          </div>
          <input type="password" v-model="pfForm.api_key" autocomplete="new-password"
                 @input="pfCleared.key = false"
                 :placeholder="pfSecretHint(!!pfStored?.api_key_set, pfStored?.api_key_hint || '')" />
          <p v-if="pfCleared.key" class="warn">保存后这条配置不再自带 x-api-key，
            跟随它的角色改用 claude 已有的配置。</p>
        </div>
        <h3>连通性测试</h3>
        <div class="tools">
          <button v-if="pfEditId" class="btn sec" :disabled="pfBusy || pfBaseUrlBad" @click="probeEditing">
            {{ pfProbing ? '测试中…' : '测试连通性' }}</button>
          <span v-if="!pfEditId" class="note" style="margin: 0">先保存再测：新建走「保存并测试」，按落库后的值探。</span>
        </div>
        <div v-if="pfEditProbe" class="pfprobe">
          <span class="note">
            {{ fmtTime(pfEditProbe.checked_at) }} · {{ pfEditProbe.probed.base_url || '未配网关' }}</span>
          <div class="probe" :class="probeCls(pfEditProbe)">
            <div class="prow"><b>{{ probeLabel(pfEditProbe) }}</b><span class="pr">{{ pfEditProbe.latency_ms }} ms</span></div>
            <div class="pdet">{{ pfEditProbe.detail }}</div>
            <div class="pmeta">stage={{ pfEditProbe.stage }}<template v-if="pfEditProbe.status !== null">
              · HTTP {{ pfEditProbe.status }}</template> · 模型 {{ pfEditProbe.probed.model || '—' }}
              · 密钥 {{ pfEditProbe.probed.has_auth ? '已带上' : '未带' }}</div>
          </div>
        </div>
      </div>
      <div class="drawer-foot">
        <span class="spacer" />
        <button class="btn sec" @click="closePf">取消</button>
        <button class="btn" :disabled="pfSaving || !pfForm.name.trim() || pfBaseUrlBad" @click="saveProfile">
          {{ pfSaving ? '保存中…' : (pfEditId ? '保存' : '保存并测试') }}</button>
      </div>
    </aside>

    <!-- 角色编辑抽屉：表单分组节卡化，保存/取消 sticky 在底部永远可见 -->
    <div v-if="editing" class="mask" @click="closeEditor" />
    <aside v-if="editing" class="drawer" role="dialog" aria-labelledby="role-drawer-title">
      <div class="drawer-head">
        <div id="role-drawer-title" class="drawer-title ellip">{{ isNew ? '新建角色' : `编辑 ${editing.name}` }}</div>
        <button class="btn sec mini" @click="closeEditor">关闭</button>
      </div>
      <div class="drawer-body">
        <h3>基本身份</h3>
        <div class="field">
          <label>名字（存进本地库，是主键）</label>
          <input v-model="editing.name" :disabled="!isNew" placeholder="如 dev / writer / ops" />
        </div>
        <div class="field">
          <label>大模型配置</label>
          <select v-model.number="editing.llm_profile_id">
            <option :value="0">跟随系统默认{{ defaultProfile ? `（当前 ${defaultProfile.name}）` : '' }}</option>
            <option v-for="p in profiles" :key="p.id" :value="p.id">
              {{ p.name }}{{ p.is_default ? '（默认）' : '' }}</option>
          </select>
          <p class="note">选一条配置当底子；下面自己填了的模型 / 网关字段仍然优先生效（逐字段覆盖）。</p>
        </div>
        <div class="two">
          <div class="field">
            <label>模型（可自填网关侧的名字）</label>
            <input v-model="editing.model" list="model-presets"
                   :placeholder="editingProfile?.model ? `留空跟随所选配置（当前 ${editingProfile.model}）` : '留空跟随所选配置'" />
          </div>
          <div class="field">
            <label>思考强度（可自定义）</label>
            <input v-model="editing.effort" list="effort-presets"
                   :placeholder="editingProfile?.effort ? `留空跟随所选配置（当前 ${editingProfile.effort}）` : '留空跟随所选配置'" />
          </div>
        </div>

        <h3>行为</h3>
        <div class="two">
          <div class="field">
            <label>唤醒条件</label>
            <select v-model="editing.wake_on">
              <option value="@me">被 @ 才醒</option>
              <option value="*">所有消息都看（组长）</option>
              <option value="off">不自动醒</option>
            </select>
          </div>
          <div class="field">
            <label>权限模式</label>
            <select v-model="editing.permission_mode">
              <option v-for="m in ['acceptEdits', 'auto', 'manual', 'bypassPermissions']" :key="m">{{ m }}</option>
            </select>
          </div>
        </div>
        <div class="two">
          <div class="field">
            <label>单轮最大工具轮数（0=不限）</label>
            <input type="number" min="0" v-model.number="editing.max_turns" />
          </div>
          <div class="field">
            <label class="ck"><input type="checkbox" v-model="memoryOn" /> 启用长期记忆</label>
          </div>
        </div>
        <div class="field">
          <label>允许的工具（逗号分隔）</label>
          <input v-model="toolsText" @change="editing && editTools(editing)"
                 placeholder="Read, Write, Edit, Bash" />
        </div>
        <div class="field">
          <label>插件目录（逗号分隔，相对仓库根，可留空）</label>
          <input v-model="pluginText" @change="editing && editPlugins(editing)" placeholder="plugins/dev" />
        </div>
        <div class="field">
          <label>MCP 配置文件（相对仓库根，可留空）</label>
          <input v-model="editing.mcp_config" placeholder="mcp/whatever.json" />
        </div>
        <div class="field">
          <label class="ck"><input type="checkbox" v-model="editing.auto_start" /> 随调度器自动上岗</label>
        </div>

        <h3>上游网关</h3>
        <p class="note">填了就只影响这一个角色，逐字段覆盖所选的大模型配置；留空则跟随所选配置
          （没选时用「大模型配置」卡片里的默认那条；配置也没配时用 <code>claude</code> 自己已有的配置）。</p>
        <div class="field">
          <label>Base URL<span v-if="!editing.base_url.trim()" class="dim">（未配置）</span></label>
          <input v-model="editing.base_url" placeholder="https://gateway:4443" autocomplete="off" />
          <p v-if="baseUrlBad" class="warn">要用 http:// 或 https:// 开头，不能有空格，
            也不要把密钥写进网址（https://密钥@网关 这种一律拒收）。</p>
        </div>
        <div class="field">
          <div class="lb">
            <label>Auth Token（Bearer）</label>
            <button v-if="editing.auth_token_set || tokenCleared" class="btn sec mini"
                    @click="clearSecret('token')">{{ tokenCleared ? '撤销清除' : '清除' }}</button>
          </div>
          <input type="password" v-model="editing.auth_token" autocomplete="new-password"
                 @input="tokenCleared = false"
                 :placeholder="secretHint(editing.auth_token_set, editing.auth_token_hint)" />
          <p v-if="tokenCleared" class="warn">保存后这个角色不再自带 Bearer，改用所选的大模型配置
            （配置也没配时用 claude 已有的配置）。</p>
        </div>
        <div class="field">
          <div class="lb">
            <label>API Key（x-api-key）</label>
            <button v-if="editing.api_key_set || keyCleared" class="btn sec mini"
                    @click="clearSecret('key')">{{ keyCleared ? '撤销清除' : '清除' }}</button>
          </div>
          <input type="password" v-model="editing.api_key" autocomplete="new-password"
                 @input="keyCleared = false"
                 :placeholder="secretHint(editing.api_key_set, editing.api_key_hint)" />
          <p v-if="keyCleared" class="warn">保存后这个角色不再自带 x-api-key，改用所选的大模型配置
            （配置也没配时用 claude 已有的配置）。</p>
        </div>
        <div v-if="!hasOwnKey" class="note">
          <template v-if="editingHasGateway">这个角色没填自己的密钥：测试与运行都会用所选配置的网关与密钥。</template>
          <template v-else>这个角色和它选的大模型配置都没配网关密钥，测不了：填一把密钥再试。</template>
        </div>

        <h3>连通性测试</h3>
        <div class="tools">
          <button class="btn sec" :disabled="probing || baseUrlBad" @click="runProbe"
                  :title="baseUrlBad ? '先把 Base URL 改成 http(s):// 开头' : ''">
            {{ probing ? '测试中…' : '测试连通性' }}
          </button>
          <span v-if="probe" class="note" style="margin: 0">
            {{ fmtTime(probe.checked_at) }} · {{ probe.probed.base_url || '未配网关' }}</span>
        </div>
        <div v-if="probe" class="probe" :class="probeCls(probe)">
          <div class="prow"><b>{{ probeLabel(probe) }}</b><span class="pr">{{ probe.latency_ms }} ms</span></div>
          <div class="pdet">{{ probe.detail }}</div>
          <div class="pmeta">stage={{ probe.stage }}<template v-if="probe.status !== null">
            · HTTP {{ probe.status }}</template> · 模型 {{ probe.probed.model || '—' }}
            · 密钥 {{ probe.probed.has_auth ? '已带上' : '未带' }}</div>
        </div>

        <h3>人设</h3>
        <div class="field">
          <label>目标（一句话说明这个角色为了什么存在）</label>
          <input v-model="editing.goal" placeholder="把后端接口按契约实现并通过自检" />
        </div>
        <div class="field">
          <label>背景故事（它出身/习惯/风格，喂给模型的补充人设）</label>
          <textarea v-model="editing.backstory" rows="4"
                    placeholder="干了多年后端，习惯先看数据模型再写接口，讨厌没有测试的改动" />
        </div>
        <div class="field">
          <label>系统提示词（岗位职责）</label>
          <textarea v-model="editing.prompt" rows="12"
                    placeholder="你是谁、负责什么、交付标准、什么时候该 @ 谁" />
        </div>
      </div>
      <div class="drawer-foot">
        <span class="spacer" />
        <button class="btn sec" @click="closeEditor">取消</button>
        <button class="btn" :disabled="saving || !editing.name || !editing.prompt.trim() || baseUrlBad"
                @click="save">{{ saving ? '保存中…' : '保存' }}</button>
      </div>
    </aside>

    <div v-if="toast" :class="['toast', bad ? 'bad' : '']">{{ toast }}</div>
  </div>
</template>

<style scoped>
/* 页面私有样式只补全局类没有的东西，颜色一律走设计 token，不引入私有灰/私有圆角。 */
.ph-title {
  font-size: 15px;
  font-weight: 650;
  line-height: 1.4;
  min-width: 0;
}
/* 「默认 / 组长」徽标：全站唯一品牌色（黄铜）只留给身份与注意力标识 */
.chip.gold {
  color: var(--brand);
  background: rgba(217, 164, 65, .1);
  border-color: rgba(217, 164, 65, .3);
}
</style>
