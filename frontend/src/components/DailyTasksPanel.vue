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

const cadenceLabel = {
  once: '一次性',
  daily: '每日',
  monthly: '每月',
  permanent: '长期免费',
}
const cadenceClass = {
  once: 'badge-blue',
  daily: 'badge-orange',
  monthly: 'badge-purple',
  permanent: 'badge-green',
}

const manualTasks = computed(() => tasks.value.filter((item) => item.claim_mode !== 'auto'))
const autoTasks = computed(() => tasks.value.filter((item) => item.claim_mode === 'auto'))
const doneCount = computed(() => manualTasks.value.filter((item) => item.done).length)
const manualCount = computed(() => manualTasks.value.length)
const autoCount = computed(() => autoTasks.value.length)

async function load() {
  loading.value = true
  error.value = ''
  try {
    const data = await api.listClaimTasks()
    tasks.value = data.tasks || []
    pending.value =
      typeof data.pending === 'number'
        ? data.pending
        : manualTasks.value.filter((t) => !t.done).length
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
          手动福利只做提醒与打勾记录，自动发放的平台仅作信息展示。本页不会自动登录或模拟签到。
        </p>
      </div>
      <button class="ghost-btn" type="button" :disabled="loading" @click="load">
        {{ loading ? '刷新中…' : '刷新' }}
      </button>
    </div>

    <div class="info-banner">
      <strong>手动 vs 自动</strong>
      <span>
        <strong>需手动领取</strong>：魔搭需每天登录确认魔粒到账；硅基 16 元券、讯飞 10 亿 Token、SEA-LION Trial Key 为一次性领取。
        打勾后系统记住时间，<strong>每日任务按北京时间跨天自动变为待办</strong>，一次性任务永久完成。
        <strong>自动领取</strong>：Groq、Gemini、Cloudflare、Cohere、OpenRouter、魔搭 API-Inference 等注册即用且按日 / 按月重置，
        智谱 GLM-Flash、硅基流动零价模型长期免费——这些无需打勾、不计入待办。
      </span>
    </div>

    <p v-if="error" class="form-error block">{{ error }}</p>
    <p v-if="notice" class="form-notice block">{{ notice }}</p>

    <div class="provider-summary">
      <span class="badge badge-orange">手动待处理 {{ pending }}</span>
      <span class="badge badge-green">手动已完成 {{ doneCount }}</span>
      <span class="badge badge-gray">手动共 {{ manualCount }} 项</span>
      <span class="badge badge-blue">自动领取 {{ autoCount }} 项</span>
    </div>

    <div v-if="loading && !tasks.length" class="empty-state">加载中…</div>

    <template v-else>
      <h4 class="claim-group-title">需手动领取 <span class="muted">（{{ manualCount }} 项，需你操作并打勾）</span></h4>
      <div class="claim-list">
        <article
          v-for="item in manualTasks"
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

      <h4 class="claim-group-title">
        自动领取 / 自动发放 <span class="muted">（{{ autoCount }} 项，无需打勾）</span>
      </h4>
      <div class="claim-list">
        <article v-for="item in autoTasks" :key="item.id" class="claim-card auto-card">
          <div class="claim-card-head">
            <div class="claim-title">
              <span class="badge badge-blue">自动领取</span>
              <strong>{{ item.name }}</strong>
              <span class="badge badge-gray">{{ cadenceLabel[item.cadence] || item.cadence }}</span>
            </div>
            <a class="link-primary" :href="item.url" target="_blank" rel="noopener">打开控制台 ↗</a>
          </div>

          <p class="claim-steps">{{ item.steps }}</p>
          <p class="claim-note auto-note">{{ item.note }}</p>

          <div class="claim-card-foot">
            <span class="muted">系统自动发放 / 自动重置，无需打勾</span>
          </div>
        </article>
      </div>
    </template>

    <p class="muted claim-footnote">
      领取页面链接来自官方公开文档，活动或改版可能导致链接失效；如打不开请到对应平台官网搜索活动名。
      免费档位变动频繁，自动额度以各平台控制台实时显示为准。本页不会代替你登录、签到或领取。
    </p>
  </section>
</template>
