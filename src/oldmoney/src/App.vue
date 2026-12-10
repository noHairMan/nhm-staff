<script setup lang="ts">
import { ref } from 'vue'
import Groups from './views/Groups.vue'
import Room from './views/Room.vue'
import Roles from './views/Roles.vue'

// 当前页签。三页都 v-show 常驻：切换只藏显示，组件与编辑草稿都不销毁
// （Roles/Groups 挂载即拉数据，等于应用启动就拉，无副作用）
const tab = ref<'room' | 'groups' | 'roles'>('room')
</script>

<template>
  <div class="app">
    <header class="top">
      <h1>oldmoney</h1>
      <span class="dim tagline">管理 AI 员工的群聊调度台</span>
      <span class="spacer" />
      <nav class="tabs" aria-label="页面切换">
        <button
          :class="{ on: tab === 'room' }"
          :aria-current="tab === 'room' ? 'page' : undefined"
          @click="tab = 'room'"
        >群聊</button>
        <button
          :class="{ on: tab === 'groups' }"
          :aria-current="tab === 'groups' ? 'page' : undefined"
          @click="tab = 'groups'"
        >组合</button>
        <button
          :class="{ on: tab === 'roles' }"
          :aria-current="tab === 'roles' ? 'page' : undefined"
          @click="tab = 'roles'"
        >角色包</button>
      </nav>
    </header>
    <!-- 群聊页把「去角色包页」的引导冒泡上来，一步直达 -->
    <Room v-show="tab === 'room'" :active="tab === 'room'" @go-roles="tab = 'roles'" @go-groups="tab = 'groups'" />
    <Groups v-show="tab === 'groups'" />
    <Roles v-show="tab === 'roles'" />
  </div>
</template>

<style scoped>
/* 品牌标语：宽屏露脸，窄屏给页签让位 */
.tagline { font-size: 12.5px; }
@media (max-width: 900px) {
  .tagline { display: none; }
}
</style>
