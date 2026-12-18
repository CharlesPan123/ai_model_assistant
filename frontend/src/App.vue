<script setup>
import { onMounted, ref } from 'vue'
import { api } from './api.js'
import AuthView from './views/AuthView.vue'
import DashboardView from './views/DashboardView.vue'

const user = ref(null)
const initializing = ref(true)

onMounted(async () => {
  try {
    const data = await api.me()
    user.value = data.user
  } catch {
    user.value = null
  } finally {
    initializing.value = false
  }
})

function handleAuthenticated(authenticatedUser) {
  user.value = authenticatedUser
}

async function handleLogout() {
  try {
    await api.logout()
  } catch {
    // 即使网络异常也返回登录页
  }
  user.value = null
}
</script>

<template>
  <div v-if="initializing" class="page-loading">正在加载…</div>
  <AuthView v-else-if="!user" @authenticated="handleAuthenticated" />
  <DashboardView v-else :user="user" @logout="handleLogout" />
</template>
