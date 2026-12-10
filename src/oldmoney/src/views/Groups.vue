<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { api } from '../api/client'
import type { Group, Role } from '../types'

// toast 统一出口（与 Roles.vue 同一口径：每次弹都重置 4 秒计时器）
const toast = ref('')
const bad = ref(false)
let toastTimer = 0
function showToast(msg: string, isBad = false) {
  toast.value = msg
  bad.value = isBad
  clearTimeout(toastTimer)
  toastTimer = window.setTimeout(() => (toast.value = ''), 4000)
}

const groups = ref<Group[]>([])
const roles = ref<Role[]>([])
const loading = ref(true)

// 编辑态：null = 关闭；name 为空 = 新建。组合名不可改（房间名），编辑时不给改名框。
const editing = ref<{ name: string; members: string[]; note: string } | null>(null)
const saving = ref(false)

// 删除走行内两步确认（与 Roles.vue 同一套）：第一下进入待确认态，3 秒不点就还原
const armDel = ref('')
let armTimer = 0
function arm(name: string) {
  clearTimeout(armTimer)
  armDel.value = name
  armTimer = window.setTimeout(() => (armDel.value = ''), 3000)
}
function disarm() {
  clearTimeout(armTimer)
  armDel.value = ''
}

async function load() {
  loading.value = true
  try {
    const [g, r] = await Promise.all([api.groups(), api.roles()])
    groups.value = g.groups
    roles.value = r.roles
  } catch (e) {
    showToast(`读取失败：${(e as Error).message}`, true)
  } finally {
    loading.value = false
  }
}

function openCreate() {
  editing.value = { name: '', members: [], note: '' }
}
function openEdit(g: Group) {
  editing.value = { name: g.name, members: [...g.members], note: g.note }
}
function closeEditor() {
  editing.value = null
}

function toggleMember(name: string) {
  const e = editing.value
  if (!e) return
  const i = e.members.indexOf(name)
  if (i >= 0) e.members.splice(i, 1)
  else e.members.push(name)
}

const nameBad = computed(() => {
  const n = (editing.value?.name || '').trim()
  // 组合名文法与角色名同一条（后端 name_ok）：中英文/数字/-/_，1~32 字
  return !!n && !/^[\w一-鿿][\w一-鿿-]{0,31}$/.test(n)
})

// 编辑 vs 新建：模板里嵌套箭头函数吃不到 v-if 的非空收窄，在这里算好再下去
const editingExists = computed(() =>
  !!editing.value && groups.value.some((g) => g.name === editing.value?.name))
const editorTitle = computed(() =>
  editingExists.value ? `编辑组合：${editing.value?.name}` : '新建组合')

async function save() {
  const e = editing.value
  if (!e || saving.value) return
  const name = e.name.trim()
  if (!name) {
    showToast('组合名不能为空', true)
    return
  }
  saving.value = true
  try {
    if (groups.value.some((g) => g.name === name)) {
      await api.updateGroup(name, { members: e.members, note: e.note })
    } else {
      await api.createGroup(name, e.members, e.note)
    }
    showToast(`已保存组合：${name}（${e.members.length} 个成员）`)
    editing.value = null
    await load()
  } catch (err) {
    showToast(`保存失败：${(err as Error).message}`, true)
  } finally {
    saving.value = false
  }
}

async function remove(g: Group) {
  if (armDel.value !== g.name) {
    arm(g.name)
    return
  }
  disarm()
  try {
    await api.deleteGroup(g.name)
    showToast(`已删除组合：${g.name}（群聊记录保留在库里）`)
    await load()
  } catch (e) {
    showToast(`删除失败：${(e as Error).message}`, true)
  }
}

// 身份色相：与 Room/Roles 同一条配方（按名字哈希 0~7 喂 .hue-N）
const hue = (name: string) => [...name].reduce((h, c) => (h * 31 + c.charCodeAt(0)) >>> 0, 0) % 8
const monogram = (name: string) => [...name].slice(0, 2).join('')

onMounted(load)
</script>

<template>
  <div class="wrap">
    <div class="head">
      <div>
        <h2>组合</h2>
        <p class="dim sub">一个组合就是一条独立群聊：成员在组内互相接力。角色是可复用的——同一个角色可以进多个组合，配置只有一份。</p>
      </div>
      <button class="btn" :disabled="!!editing" @click="openCreate">＋ 新建组合</button>
    </div>

    <p v-if="toast" :class="['toast', { bad }]" role="status">{{ toast }}</p>

    <p v-if="loading && !groups.length" class="hint">读取中…</p>
    <div v-else-if="!groups.length" class="empty">
      <p>还没有组合。先建一个，把角色勾进去，组合内就能互相对话接力了。</p>
      <button class="btn sec mini" @click="openCreate">新建第一个组合</button>
    </div>

    <div class="cards">
      <div v-for="g in groups" :key="g.name" class="card">
        <div class="ghead">
          <span :class="['avatar', `hue-${hue(g.name)}`]">{{ monogram(g.name) }}</span>
          <b>{{ g.name }}</b>
          <span class="dim">{{ g.members.length }} 个成员</span>
          <span class="spacer" />
          <button class="btn sec mini" :disabled="!!editing" @click="openEdit(g)">编辑</button>
          <button
            :class="['btn', 'mini', armDel === g.name ? 'danger arm' : 'danger']"
            @click="remove(g)"
          >{{ armDel === g.name ? '再点一下确认删除' : '删除' }}</button>
        </div>
        <p v-if="g.note" class="dim note">{{ g.note }}</p>
        <div class="chips">
          <span v-for="m in g.members" :key="m" :class="['chip', `hue-${hue(m)}`]">{{ m }}</span>
          <span v-if="!g.members.length" class="dim">（还没有成员，点「编辑」勾选角色）</span>
        </div>
      </div>
    </div>

    <!-- 编辑面板：新建/编辑共用。组合名只在新建时可填，编辑时只读（房间名，改了历史对不上）。 -->
    <div v-if="editing" class="mask" @click="closeEditor" />
    <aside v-if="editing" class="editor" role="dialog" aria-label="组合编辑">
      <h3>{{ editorTitle }}</h3>
      <label class="fld">
        <span>组合名（即房间名，建好后不可改）</span>
        <input
          v-model="editing.name"
          :disabled="editingExists"
          placeholder="如：开发组、值班室"
          :class="{ bad: nameBad }"
        >
        <span v-if="nameBad" class="flderr">只能用中英文/数字/-/_，最长 32 字</span>
      </label>
      <label class="fld">
        <span>说明（可选）</span>
        <input v-model="editing.note" placeholder="这个组合负责什么">
      </label>
      <div class="fld">
        <span>成员（勾选角色；同一角色可以进多个组合）</span>
        <div class="member-pick">
          <button
            v-for="r in roles"
            :key="r.name"
            type="button"
            :class="['pick', { on: editing.members.includes(r.name) }]"
            @click="toggleMember(r.name)"
          >
            <span :class="['avatar', `hue-${hue(r.name)}`]">{{ monogram(r.name) }}</span>
            {{ r.name }}
          </button>
          <p v-if="!roles.length" class="hint">还没有角色。先去「角色包」页建员工，再来组队。</p>
        </div>
      </div>
      <div class="row tail">
        <button class="btn sec" @click="closeEditor">取消</button>
        <button class="btn" :disabled="saving || !editing.name.trim() || nameBad" @click="save">
          {{ saving ? '保存中…' : '保存' }}
        </button>
      </div>
    </aside>
  </div>
</template>

<style scoped>
.wrap { padding: 16px 20px 40px; max-width: 980px; margin: 0 auto; }
.head { display: flex; align-items: flex-end; gap: 16px; margin-bottom: 14px; }
.head h2 { margin: 0 0 4px; font-size: 18px; }
.sub { margin: 0; font-size: 12.5px; max-width: 560px; }

.cards { display: flex; flex-direction: column; gap: 10px; }
.card {
  background: var(--panel);
  border: 1px solid var(--line-soft);
  border-radius: var(--r-m);
  padding: 12px 14px;
}
.ghead { display: flex; align-items: center; gap: 8px; }
.ghead b { font-size: 14.5px; }
.note { margin: 6px 0 0; font-size: 12.5px; }
.chips { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 10px; }
.chip {
  font-size: 12px;
  padding: 2px 10px;
  border-radius: var(--r-pill);
  background: color-mix(in srgb, var(--id) 14%, transparent);
  border: 1px solid color-mix(in srgb, var(--id) 35%, transparent);
  color: var(--fg);
}

/* 编辑抽屉：右侧滑出，与编辑角色的抽屉同一观感 */
.mask {
  position: fixed; inset: 0; background: rgba(4, 8, 16, .6); z-index: 40;
}
.editor {
  position: fixed; top: 0; right: 0; bottom: 0; width: min(420px, 92vw); z-index: 41;
  background: var(--panel); border-left: 1px solid var(--line);
  padding: 18px; overflow-y: auto;
  display: flex; flex-direction: column; gap: 14px;
}
.editor h3 { margin: 0; font-size: 15px; }
.fld { display: flex; flex-direction: column; gap: 6px; font-size: 12.5px; color: var(--mut); }
.fld input {
  background: var(--well); border: 1px solid var(--line); border-radius: var(--r-s);
  color: var(--fg); padding: 8px 10px; font-size: 13px;
}
.fld input:focus { outline: none; border-color: var(--brand); box-shadow: 0 0 0 3px var(--ring); }
.fld input.bad { border-color: var(--err); }
.flderr { color: var(--err-hi); font-size: 12px; }
.member-pick { display: flex; flex-wrap: wrap; gap: 6px; }
.pick {
  display: inline-flex; align-items: center; gap: 6px;
  background: var(--well); border: 1px solid var(--line); border-radius: var(--r-pill);
  color: var(--mut); padding: 4px 12px 4px 4px; font-size: 12.5px; cursor: pointer;
}
.pick:hover { border-color: var(--brand); color: var(--fg); }
.pick.on {
  border-color: var(--brand); color: var(--fg);
  background: color-mix(in srgb, var(--brand) 14%, var(--well));
}
.tail { margin-top: auto; display: flex; justify-content: flex-end; gap: 8px; }

.toast {
  position: fixed; left: 50%; bottom: 28px; transform: translateX(-50%);
  background: var(--panel-3); color: var(--fg); border: 1px solid var(--line);
  border-radius: var(--r-pill); padding: 8px 18px; font-size: 13px; z-index: 60;
  box-shadow: 0 6px 24px rgba(0, 0, 0, .4);
}
.toast.bad { border-color: var(--err); color: var(--err-hi); }
</style>
