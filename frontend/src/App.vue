<script setup lang="ts">
import { ref } from 'vue'
import Room from './views/Room.vue'
import Roles from './views/Roles.vue'

const tab = ref<'room' | 'roles'>('room')
</script>

<template>
  <div class="app">
    <header class="top">
      <h1>nhm-staff</h1>
      <nav class="tabs">
        <button :class="{ on: tab === 'room' }" @click="tab = 'room'">群聊</button>
        <button :class="{ on: tab === 'roles' }" @click="tab = 'roles'">角色包</button>
      </nav>
    </header>
    <Room v-show="tab === 'room'" />
    <Roles v-if="tab === 'roles'" />
  </div>
</template>
