<script setup>
import { computed, onMounted, ref } from 'vue'
import { api } from '../api.js'
import { formatDateTime } from '../utils/format.js'

const tasks = ref([])
const pending = ref(0)
const loading = ref(true)
const error = ref('')
const notice = ref('')
const busyId = ref(null)

const cadenceLabel = { once: '一次性', daily: '每日' }
const cadenceClass = { once: 'badge-blue', daily: 'badge-orange' }

const doneCount = computed(() => tasks.value.filter((item) => item.done).length)

async function load() {
  loading.value = true
  error.value = ''
  try {
    const data = await api.listClaimTasks()
    tasks.value = data.tasks || []
    pending.value = typeof data.pending === 'number' ? data.pending : tasks.value.filter((t) => !t.done).length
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

async function markDone(item) {
  busyId.value = item.id
  error.value = ''
  try {
    await api.claimTask(item.id)
    showNotice(`已记录「${item.name}」本次领取，下次打开会自动判断是否需要再领。`)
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
        <h3>免费额度领取清单</h3>
        <p class="muted">
          部分平台的免费额度需要你手动领取或登录确认。这里只做提醒与打勾记录，不会自动登录或模拟签到。
        </p>
      </div>
      <button class="ghost-btn" type="button" :disabled="loading" @click="load">
        {{ loading ? '刷新中…' : '刷新' }}
      </button>
    </div>

    <div class="info-banner">
      <strong>为什么需要这个清单</strong>
      <span>
        大多数平台注册即自动发放额度、按日 / 按月自动重置，无需领取。这里只列出少数需要你手动操作的福利：
        魔搭需每天登录确认魔粒到账；硅基 16 元券、讯飞 10 亿 Token、SEA-LION Trial Key 均为一次性领取。
        打勾后系统记住时间，<strong>每日任务按北京时间跨天自动变为待办</strong>，一次性任务永久标记完成。
      </span>
    </div>

    <p v-if="error" class="form-error block">{{ error }}</p>
    <p v-if="notice" class="form-notice block">{{ notice }}</p>

    <div class="provider-summary">
      <span class="badge badge-orange">待处理 {{ pending }}</span>
      <span class="badge badge-green">已完成 {{ doneCount }}</span>
      <span class="badge badge-gray">共 {{ tasks.length }} 项</span>
    </div>

    <div v-if="loading && !tasks.length" class="empty-state">加载中…</div>

    <div v-else class="claim-list">
      <article
        v-for="item in tasks"
        :key="item.id"
        :class="['claim-card', { done: item.done }]"
      >
        <div class="claim-card-head">
          <div class="claim-title">
            <span
              :class="['badge', item.done ? 'badge-green' : cadenceClass[item.cadence] || 'badge-gray']"
            >
              {{ item.done ? '已完成' : '待领取' }}
            </span>
            <strong>{{ item.name }}</strong>
            <span class="badge badge-gray">{{ cadenceLabel[item.cadence] || item.cadence }}</span>
          </div>
          <a class="link-primary" :href="item.url" target="_blank" rel="noopener">打开领取页 ↗</a>
        </div>

        <p class="claim-steps">{{ item.steps }}</p>
        <p class="claim-note">{{ item.note }}</p>

        <div class="claim-card-foot">
          <span class="muted">
            上次领取：{{ item.last_claimed_at ? formatDateTime(item.last_claimed_at) : '从未' }}
          </span>
          <button
            class="primary-btn"
            type="button"
            :disabled="item.done || busyId === item.id"
            @click="markDone(item)"
          >
            {{ busyId === item.id ? '记录中…' : item.done ? '已完成' : '我已领取，打勾' }}
          </button>
        </div>
      </article>
    </div>

    <p class="muted claim-footnote">
      领取页面链接来自官方公开文档，活动或改版可能导致链接失效；如打不开请到对应平台官网搜索活动名。
      本页不会代替你登录、签到或领取，仅记录你手动操作的时间。
    </p>
  </section>
</template>
