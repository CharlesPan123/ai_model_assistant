<script setup>
import { computed, ref } from 'vue'
import ApiKeysPanel from '../components/ApiKeysPanel.vue'
import StatsPanel from '../components/StatsPanel.vue'
import ProvidersPanel from '../components/ProvidersPanel.vue'
import ProviderConfigPanel from '../components/ProviderConfigPanel.vue'
import DailyTasksPanel from '../components/DailyTasksPanel.vue'
import AdminUsersPanel from '../components/AdminUsersPanel.vue'

const props = defineProps({
  user: { type: Object, required: true },
})

defineEmits(['logout'])

const activeTab = ref('keys')

// 所有账户都是独立租户，管理员与其他角色拥有相同的业务功能；管理员额外拥有「用户管理」页面
const tabs = computed(() => {
  const items = [
    { id: 'keys', label: 'API Key 管理' },
    { id: 'stats', label: '使用统计' },
    { id: 'providers', label: '模型渠道' },
    { id: 'provider-config', label: '厂商 API Key 配置' },
    { id: 'daily-tasks', label: '免费额度领取' },
  ]
  if (props.user.is_admin) {
    items.push({ id: 'admin-users', label: '用户管理' })
  }
  return items
})

const activeLabel = computed(
  () => tabs.value.find((tab) => tab.id === activeTab.value)?.label || ''
)
</script>

<template>
  <div class="dashboard">
    <aside class="sidebar">
      <div class="sidebar-brand">
        <span class="brand-logo">AI</span>
        <div>
          <strong>AI 模型助手</strong>
          <small>项目管理控制台</small>
        </div>
      </div>

      <nav class="sidebar-nav">
        <button
          v-for="tab in tabs"
          :key="tab.id"
          type="button"
          :class="['nav-item', { active: activeTab === tab.id }]"
          @click="activeTab = tab.id"
        >
          {{ tab.label }}
        </button>
      </nav>

      <div class="sidebar-user">
        <div class="user-avatar">{{ props.user.username.slice(0, 1).toUpperCase() }}</div>
        <div class="user-meta">
          <strong>{{ props.user.username }}</strong>
          <span :class="['badge', props.user.is_admin ? 'badge-blue' : 'badge-gray']">
            {{ props.user.is_admin ? '管理员' : '普通用户' }}
          </span>
        </div>
      </div>
      <button class="ghost-btn block" type="button" @click="$emit('logout')">退出登录</button>
    </aside>

    <div class="main">
      <header class="topbar">
        <h2>{{ activeLabel }}</h2>
        <span class="topbar-sub">{{ props.user.is_admin ? '管理员视图' : '个人视图' }}</span>
      </header>

      <main class="content">
        <ApiKeysPanel v-if="activeTab === 'keys'" />
        <StatsPanel v-else-if="activeTab === 'stats'" />
        <ProvidersPanel v-else-if="activeTab === 'providers'" />
        <ProviderConfigPanel v-else-if="activeTab === 'provider-config'" />
        <DailyTasksPanel v-else-if="activeTab === 'daily-tasks'" />
        <AdminUsersPanel
          v-else-if="activeTab === 'admin-users' && props.user.is_admin"
          :current-user-id="props.user.id"
        />
      </main>
    </div>
  </div>
</template>
