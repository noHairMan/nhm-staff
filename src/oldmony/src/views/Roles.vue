<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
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

// 编辑态 = 读视图 + 两个只写不读的密钥草稿（后端永不回传原文，所以初值只能是空）。
interface Form extends Role {
  auth_token: string
  api_key: string
}

const roles = ref<Role[]>([])
const editing = ref<Form | null>(null)
const isNew = ref(false)
const toast = ref('')
const bad = ref(false)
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
    toast.value = `读取失败：${(e as Error).message}`
    bad.value = true
  }
}

// ---------------------------------------------------------------- 大模型配置（可多条）
// 系统里可以有多条命名配置（llm_profiles 表），角色通过 llm_profile_id 选一条，0 = 默认那条。
// 角色自己填的字段仍逐字段覆盖所选配置——选择与直配并存，解析链只有后端 effective_llm 一份。

const profiles = ref<LLMProfilePublic[]>([])
const pfOpen = ref(false)
const pfEditId = ref(0)      // 0 = 新建；>0 = 正在编辑这条配置
const pfSaving = ref(false)
const pfProbing = ref(false)
const pfProbe = ref<ProbeResult | null>(null)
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
    toast.value = `大模型配置读取失败：${(e as Error).message}`
  }
}

function openPfNew() {
  pfEditId.value = 0
  pfStored.value = null
  pfOpen.value = true
  pfProbe.value = null
  pfCleared.value = { token: false, key: false }
  pfDirty.value = { name: false, model: false, effort: false, base_url: false }
  pfForm.value = { name: '', model: '', effort: '', base_url: '', auth_token: '', api_key: '' }
}

function editProfile(p: LLMProfilePublic) {
  pfEditId.value = p.id
  pfStored.value = p
  pfOpen.value = true
  pfProbe.value = null
  pfCleared.value = { token: false, key: false }
  pfDirty.value = { name: false, model: false, effort: false, base_url: false }
  pfForm.value = { name: p.name, model: p.model, effort: p.effort, base_url: p.base_url, auth_token: '', api_key: '' }
}

function closePf() {
  pfOpen.value = false
  pfProbe.value = null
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
  bad.value = false
  try {
    if (pfEditId.value) {
      const p = await api.updateLLMProfile(pfEditId.value, pfBody())
      toast.value = `配置已保存：${p.name}`
      await loadProfiles()
      closePf()
    } else {
      const p = await api.createLLMProfile(pfCreateBody())
      await loadProfiles()
      closePf()
      toast.value = `配置已新建：${p.name}，正在测试连通性…`
      await probeRow(p)       // 新建态没有 pid 可探：先落库拿到 id，再按库值探
    }
  } catch (e) {
    bad.value = true
    toast.value = `保存失败：${(e as Error).message}`    // 重名 / 缺名等 400 文案在这里透出
  } finally {
    pfSaving.value = false
  }
}

// 编辑态探针：探「这份表单保存后会是什么」，body 按 pfBody 的三态只带动过的字段。
async function probeEditing() {
  if (!pfEditId.value || pfProbing.value || pfBaseUrlBad.value) return
  pfProbing.value = true
  pfProbe.value = null
  try {
    pfProbe.value = await api.probeLLMProfile(pfEditId.value, pfBody())
  } catch (e) {
    pfProbe.value = failPfProbe((e as Error).message)
  } finally {
    pfProbing.value = false
  }
}

// 行内探针 / 新建后的「保存并测试」：探的是库里已存的值（body 全不传 = 全保持）。
// 后端同一条配置同时只让测一个，撞上了会直接回失败文案，这里只管把它显示出来。
async function probeRow(p: LLMProfilePublic) {
  if (pfProbing.value) return
  pfProbing.value = true
  pfProbe.value = null
  try {
    pfProbe.value = await api.probeLLMProfile(p.id, {})
  } catch (e) {
    pfProbe.value = failPfProbe((e as Error).message, p)
  } finally {
    pfProbing.value = false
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

const pfProbeCls = computed(() => {
  const p = pfProbe.value
  if (!p) return ''
  if (p.stage === 'limited') return 'warn'
  return p.ok ? 'good' : 'bad'
})

const pfProbeLabel = computed(() => {
  const p = pfProbe.value
  if (!p) return ''
  return STAGE_TEXT[p.stage] || (p.ok ? `通（${p.stage}）` : `不通（${p.stage}）`)
})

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
    toast.value = `系统默认已切换为：${p.name}`
    await loadProfiles()
  } catch (e) {
    bad.value = true
    toast.value = `切换默认失败：${(e as Error).message}`
  }
}

async function delProfile(p: LLMProfilePublic) {
  if (!confirm(`删除大模型配置 ${p.name}？（引用它的角色会自动改回跟随默认）`)) return
  try {
    await api.deleteLLMProfile(p.id)
    if (pfEditId.value === p.id) closePf()      // 正在编辑的那条被删了，表单别再留着
    else pfProbe.value = null                   // 卡片下面挂着的测试结果也别再替它说话
    // 后端把引用它的角色挪回了 0，角色列表不重读的话「配置=」列还会挂着旧名字
    await Promise.all([loadProfiles(), load()])
  } catch (e) {
    bad.value = true
    toast.value = `删除失败：${(e as Error).message}`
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

function startEdit(form: Form) {
  editing.value = form
  tokenCleared.value = false
  keyCleared.value = false
  probe.value = null
  toolsText.value = form.allowed_tools.join(', ')
  pluginText.value = form.plugin_dirs.join(', ')
}

function open(r: Role) {
  bad.value = false
  isNew.value = false
  startEdit({
    ...r, allowed_tools: [...r.allowed_tools], plugin_dirs: [...r.plugin_dirs],
    auth_token: '', api_key: '',
  })
}

function create() {
  bad.value = false
  isNew.value = true
  startEdit(blank())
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
  bad.value = false
  try {
    const res = await api.saveRole(name, formBody())
    toast.value = `已存进本地库：${res.name || name}`
    editing.value = null
    await load()
  } catch (e) {
    bad.value = true
    toast.value = `保存失败：${(e as Error).message}`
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
  bad.value = false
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

const probeCls = computed(() => {
  const p = probe.value
  if (!p) return ''
  if (p.stage === 'limited') return 'warn'   // 限流其实是通的，别渲染成失败
  return p.ok ? 'good' : 'bad'
})

const probeLabel = computed(() => {
  const p = probe.value
  if (!p) return ''
  return STAGE_TEXT[p.stage] || (p.ok ? `通（${p.stage}）` : `不通（${p.stage}）`)
})

// 后端给的是 UTC ISO，直接截字符串会在东八区少显示 8 小时。
function fmtTime(iso: string) {
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleTimeString()
}

async function del(r: Role) {
  if (!confirm(`删除角色 ${r.name}？（只删本地库里的这一行，历史消息保留）`)) return
  try {
    await api.deleteRole(r.name)
    if (editing.value?.name === r.name) editing.value = null
    await load()
  } catch (e) {
    bad.value = true
    toast.value = `删除失败：${(e as Error).message}`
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

onMounted(() => {
  load()
  loadProfiles()
  setTimeout(() => (toast.value = ''), 4000)
})
</script>

<template>
  <div class="body">
    <div class="pane">
      <p class="hint">
        一个角色 = 系统提示词 + 模型/权限/工具 + 它自己的上游网关，全部存在本地库里（不再是
        <code>roles/*.yaml</code>，yaml 只剩首次建库的种子和导出格式）。
        保存后调度器下一次扫描即生效，不用重启。<code>wake_on=*</code> 的角色是组长，任何发言都会叫他。
      </p>
      <div class="card syscard">
        <h4>大模型配置
          <span class="spacer" />
          <button class="btn sec" @click="pfOpen ? closePf() : openPfNew()">
            {{ pfOpen ? '收起' : '新建配置' }}</button>
        </h4>
        <p class="note">系统里可以有多条命名配置，角色在下拉里选一条；「默认」那条是角色没选
          （或选的已删除）时的兜底。角色自己填了的字段仍然优先生效——选择与直配并存。</p>
        <div v-for="p in profiles" :key="p.id" class="pfrow">
          <div class="row">
            <b>{{ p.name }}</b>
            <span v-if="p.is_default" class="chip">默认</span>
            <span class="spacer" />
            <button v-if="!p.is_default" class="btn sec mini" @click="setDefaultPf(p)">设为默认</button>
            <button class="btn sec mini" @click="editProfile(p)">编辑</button>
            <button class="btn sec mini" :disabled="pfProbing" @click="probeRow(p)">
              {{ pfProbing ? '测试中…' : '测试' }}</button>
            <button class="btn danger mini" @click="delProfile(p)">删除</button>
          </div>
          <div class="row">
            <span class="chip">{{ p.model || '未配模型' }}</span>
            <span class="chip">{{ p.effort || '未配强度' }}</span>
            <span class="chip" :class="{ gw: pfHasGateway(p) }">
              {{ pfHasGateway(p) ? '已配网关' : '未配网关' }}</span>
            <span v-if="p.auth_token_set" class="chip dim">Bearer ····{{ p.auth_token_hint }}</span>
            <span v-if="p.api_key_set" class="chip dim">x-api-key ····{{ p.api_key_hint }}</span>
            <span v-if="p.updated" class="chip dim">更新于 {{ fmtTime(p.updated) }}</span>
          </div>
          <div v-if="p.base_url" class="note" style="margin:0">{{ p.base_url }}</div>
        </div>
        <p v-if="!profiles.length" class="note">还没有任何配置：新建一条给角色选；不建也行，
          角色留空网关字段就直接用 <code>claude</code> 自己已有的配置。</p>
        <template v-if="pfOpen">
          <h4>{{ pfEditId ? `编辑配置：${pfStored?.name || ''}` : '新建配置' }}</h4>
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
          <div class="tools">
            <button class="btn" :disabled="pfSaving || !pfForm.name.trim() || pfBaseUrlBad" @click="saveProfile">
              {{ pfSaving ? '保存中…' : (pfEditId ? '保存' : '保存并测试') }}</button>
            <button v-if="pfEditId" class="btn sec" :disabled="pfProbing || pfBaseUrlBad" @click="probeEditing">
              {{ pfProbing ? '测试中…' : '测试连通性' }}</button>
          </div>
        </template>
        <!-- 探针结果放在表单外：行内「测试」表单没开也要看得到；「保存并测试」先落库再探，
             表单已经收起，结果不能跟着一起消失 -->
        <div v-if="pfProbe" class="pfprobe">
          <span class="note">
            {{ fmtTime(pfProbe.checked_at) }} · {{ pfProbe.probed.base_url || '未配网关' }}</span>
          <div class="probe" :class="pfProbeCls">
            <div class="prow"><b>{{ pfProbeLabel }}</b><span class="pr">{{ pfProbe.latency_ms }} ms</span></div>
            <div class="pdet">{{ pfProbe.detail }}</div>
            <div class="pmeta">stage={{ pfProbe.stage }}<template v-if="pfProbe.status !== null">
              · HTTP {{ pfProbe.status }}</template> · 模型 {{ pfProbe.probed.model || '—' }}
              · 密钥 {{ pfProbe.probed.has_auth ? '已带上' : '未带' }}</div>
          </div>
        </div>
        <!-- 预设下拉放配置卡片里（它永远在 DOM）：放角色编辑抽屉内的话，抽屉一关，
             配置表单的 model/effort 输入就丢了 datalist -->
        <datalist id="model-presets"><option v-for="m in MODEL_PRESETS" :key="m" :value="m" /></datalist>
        <datalist id="effort-presets"><option v-for="m in EFFORT_PRESETS" :key="m" :value="m" /></datalist>
      </div>
      <div class="grid">
        <div v-for="r in roles" :key="r.name" class="card">
          <h4>
            {{ r.name }}
            <span v-if="r.wake_on === '*'" class="chip">组长</span>
            <span v-if="!r.auto_start" class="chip">手动</span>
            <span v-if="isOn(r.memory)" class="chip">长期记忆</span>
            <span class="spacer" />
            <button class="btn sec" @click="open(r)">编辑</button>
            <button class="btn danger" @click="del(r)">删除</button>
          </h4>
          <div class="row"><span class="chip">{{ r.model || '跟随配置' }}</span><span class="chip">{{ r.effort || '跟随配置' }}</span>
            <span class="chip dim">配置={{ profileName(r) }}</span>
            <span class="chip">{{ r.permission_mode }}</span>
            <span class="chip">{{ r.allowed_tools.length }} 工具</span>
            <span class="chip" :class="{ gw: !!r.base_url || !!r.auth_token_set || !!r.api_key_set }">
              {{ gwChip(r) }}</span></div>
          <div v-if="r.goal" class="goal">{{ r.goal }}</div>
          <div class="text" style="margin-top:8px;color:var(--mut);font-size:12.5px;white-space:pre-wrap">{{
            r.prompt.slice(0, 220) }}{{ r.prompt.length > 220 ? '…' : '' }}</div>
        </div>
      </div>
      <div class="tools"><button class="btn" @click="create">新建角色</button></div>
    </div>

    <aside v-if="editing" class="side panel">
      <h3>{{ isNew ? '新建角色' : `编辑 ${editing.name}` }}</h3>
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
        <span v-if="probe" class="note">
          {{ fmtTime(probe.checked_at) }} · {{ probe.probed.base_url || '未配网关' }}
        </span>
      </div>
      <div v-if="probe" class="probe" :class="probeCls">
        <div class="prow"><b>{{ probeLabel }}</b><span class="pr">{{ probe.latency_ms }} ms</span></div>
        <div class="pdet">{{ probe.detail }}</div>
        <div class="pmeta">stage={{ probe.stage }}<template v-if="probe.status !== null">
          · HTTP {{ probe.status }}</template> · 模型 {{ probe.probed.model || '—' }}
          · 密钥 {{ probe.probed.has_auth ? '已带上' : '未带' }}</div>
      </div>

      <h3>岗位职责</h3>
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
      <div class="row"><input id="auto" type="checkbox" v-model="editing.auto_start" style="width:auto" />
        <label for="auto" style="margin:0">随调度器自动上岗</label></div>
      <div class="tools">
        <button class="btn" :disabled="saving || !editing.name || !editing.prompt.trim() || baseUrlBad"
                @click="save">{{ saving ? '保存中…' : '保存' }}</button>
        <button class="btn sec" @click="editing = null">取消</button>
      </div>
    </aside>

    <div v-if="toast" :class="['toast', bad ? 'bad' : '']">{{ toast }}</div>
  </div>
</template>

<style scoped>
/* 只写本组件需要的东西，颜色沿用 styles.css 里 pill / msg 已经用过的那几档。 */
.panel { width: 430px; }
.syscard { margin-bottom: 12px; }
.pfrow { border: 1px solid var(--line); border-radius: 9px; padding: 8px 10px; margin-bottom: 6px; }
.pfrow .row { margin: 2px 0; }
.pfrow b { font-size: 13px; }
.pfprobe { margin-top: 6px; }
.chip.dim { color: #6f7889; background: transparent; }
.chip.gw { color: #93c5fd; background: #141f33; }
.goal { margin-top: 8px; font-size: 12.5px; color: var(--fg); }
.lb { display: flex; align-items: center; gap: 8px; }
.lb label { flex: 1; }
.btn.mini { padding: 0 9px; font-size: 11.5px; border-radius: 6px; }
.ck { display: flex; align-items: center; gap: 7px; margin: 0; font-size: 12.5px; color: var(--fg); }
.ck input { width: auto; }
.dim { color: #6f7889; }
.note { color: var(--mut); font-size: 11.5px; margin: 2px 0 8px; }
.warn { color: #fcd34d; font-size: 11.5px; margin: 3px 0 0; }
.probe { border: 1px solid var(--line); border-radius: 9px; padding: 8px 10px; margin: 4px 0 8px; }
.probe.good { border-color: #1f4a2c; background: #14291c; }
.probe.good .prow b { color: #86efac; }
.probe.warn { border-color: #5a4519; background: #2b2210; }
.probe.warn .prow b { color: #fcd34d; }
.probe.bad { border-color: #5a1f22; background: #2a1517; }
.probe.bad .prow b { color: #fca5a5; }
.prow { display: flex; align-items: baseline; gap: 8px; font-size: 13px; }
.pr { margin-left: auto; color: var(--mut); font-size: 11.5px; white-space: nowrap; }
.pdet { font-size: 12.5px; margin-top: 3px; white-space: pre-wrap; word-break: break-word; }
.pmeta { font-size: 11.5px; color: var(--mut); margin-top: 4px; }
</style>
