<script setup>
import { computed, onMounted, ref } from 'vue'
import { api } from '../api.js'
import { formatDateTime } from '../utils/format.js'

const props = defineProps({
  currentUserId: { type: Number, default: null },
})

const users = ref([])
const total = ref(0)
const loading = ref(true)
const error = ref('')
const notice = ref('')
const busyId = ref(null)

const disabledCount = computed(() => users.value.filter((item) => item.disabled).length)
const activeCount = computed(() => total.value - disabledCount.value)

async function load() {
  loading.value = true
  error.value = ''
  try {
    const data = await api.listUsers()
    users.value = data.users || []
    total.value = typeof data.total === 'number' ? data.total : users.value.length
  } catch (err) {
    error.value = err.message || '加载失败'
  } finally {
    loading.value = false
  }
}

function showNotice(message) {
  notice.value = message
  window.setTimeout(() => {
    if (notice.value === message) notice.value = ''
  }, 4000)
}

async function toggleDisabled(item) {
  const nextDisabled = !item.disabled
  const actionLabel = nextDisabled ? '禁用' : '恢复'
  const extra = nextDisabled ? '禁用后该账号无法登录，且已登录会话与 API Key 会立即失效。' : ''
  const confirmed = window.confirm(`确定${actionLabel}账号「${item.username}」的登录吗？${extra}`)
  if (!confirmed) return
  busyId.value = item.id
  error.value = ''
  try {
    const data = await api.setUserDisabled(item.id, nextDisabled)
    showNotice(`已${actionLabel}账号「${data.item.username}」的登录。`)
    await load()
  } catch (err) {
    error.value = err.message || '操作失败'
  } finally {
    busyId.value = null
  }
}

onMounted(load)
</script>

<template>
  <section class="panel">
    <div class="panel-head">
      <div>
        <h3>用户管理</h3>
        <p class="muted">查看平台注册用户数量与列表，并可禁用或恢复指定账号登录。</p>
      </div>
      <button class="ghost-btn" type="button" :disabled="loading" @click="load">
        {{ loading ? '刷新中…' : '刷新' }}
      </button>
    </div>

    <div class="info-banner">
      <strong>说明</strong>
      <span>
        管理员可在此查看已注册用户总数，并禁用/恢复普通账号登录。禁用后该账号无法登录，已登录会话与 API Key 调用会立即失效；管理员不能禁用当前登录的自己。
      </span>
    </div>

    <p v-if="error" class="form-error block">{{ error }}</p>
    <p v-if="notice" class="form-notice block">{{ notice }}</p>

    <div class="provider-summary">
      <span class="badge badge-blue">已注册用户 {{ total }} 人</span>
      <span class="badge badge-green">正常 {{ activeCount }}</span>
      <span class="badge badge-red">已禁用 {{ disabledCount }}</span>
    </div>

    <div v-if="loading && !users.length" class="empty-state">加载中…</div>

    <div v-else class="table-wrap">
      <table class="data-table">
        <thead>
          <tr>
            <th>用户名</th>
            <th>角色</th>
            <th>登录状态</th>
            <th>注册时间</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-if="!users.length">
            <td colspan="5" class="empty-cell">暂无注册用户</td>
          </tr>
          <tr v-for="item in users" v-else :key="item.id">
            <td class="strong-cell">{{ item.username }}</td>
            <td>
              <span :class="['badge', item.is_admin ? 'badge-blue' : 'badge-gray']">
                {{ item.is_admin ? '管理员' : '普通用户' }}
              </span>
            </td>
            <td>
              <span :class="['badge', item.disabled ? 'badge-red' : 'badge-green']">
                {{ item.disabled ? '已禁用' : '正常' }}
              </span>
            </td>
            <td class="nowrap-cell">{{ formatDateTime(item.created_at) }}</td>
            <td class="nowrap-cell">
              <span v-if="item.id === props.currentUserId" class="muted">当前账号</span>
              <button
                v-else
                :class="item.disabled ? 'link-primary' : 'link-danger'"
                type="button"
                :disabled="busyId === item.id"
                @click="toggleDisabled(item)"
              >
                {{ busyId === item.id ? '处理中…' : item.disabled ? '恢复登录' : '禁用登录' }}
              </button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>
</template>
