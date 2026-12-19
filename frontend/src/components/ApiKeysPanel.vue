<script setup>
import { onMounted, ref } from 'vue'
import { api } from '../api.js'
import { formatDateTime } from '../utils/format.js'

const keys = ref([])
const loading = ref(true)
const error = ref('')
const notice = ref('')

const showCreate = ref(false)
const newName = ref('')
const creating = ref(false)
const createError = ref('')

const createdKey = ref('')
const createdItem = ref(null)
const copied = ref(false)

async function load() {
  loading.value = true
  error.value = ''
  try {
    const data = await api.listKeys()
    keys.value = data.keys || []
  } catch (err) {
    error.value = err.message || '加载失败'
  } finally {
    loading.value = false
  }
}

function openCreate() {
  newName.value = ''
  createError.value = ''
  showCreate.value = true
}

async function submitCreate() {
  const name = newName.value.trim()
  if (!name) {
    createError.value = '请输入 API Key 名称'
    return
  }
  creating.value = true
  createError.value = ''
  try {
    const data = await api.createKey(name)
    createdKey.value = data.key
    createdItem.value = data.item
    copied.value = false
    showCreate.value = false
    await load()
  } catch (err) {
    createError.value = err.message || '创建失败'
  } finally {
    creating.value = false
  }
}

async function copyCreatedKey() {
  try {
    await navigator.clipboard.writeText(createdKey.value)
    copied.value = true
    setTimeout(() => (copied.value = false), 2000)
  } catch {
    copied.value = false
    notice.value = '浏览器不允许自动复制，请手动选中上方密钥复制'
  }
}

function closeCreatedModal() {
  createdKey.value = ''
  createdItem.value = null
}

async function removeKey(item) {
  const confirmed = window.confirm(
    `确定删除 API Key「${item.name}」吗？删除后使用该 Key 的调用将立即失败，且无法恢复。`
  )
  if (!confirmed) return
  error.value = ''
  try {
    await api.deleteKey(item.id)
    await load()
  } catch (err) {
    error.value = err.message || '删除失败'
  }
}

onMounted(load)
</script>

<template>
  <section class="panel">
    <div class="panel-head">
      <div>
        <h3>API Key 管理</h3>
        <p class="muted">API Key 属于当前账户，仅自己可见可用，用于调用统一入口 <code>POST /v1/chat/completions</code>。</p>
      </div>
      <button class="primary-btn" type="button" @click="openCreate">＋ 新建 API Key</button>
    </div>

    <div class="info-banner">
      <strong>说明</strong>
      <span>
        API Key 按账户相互隔离；调用时后端会自动在当前账户已接入的免费模型渠道间切换，并保持完整对话上下文。
        完整密钥仅在创建时显示一次，请妥善保存，勿泄露给他人。
      </span>
    </div>

    <p v-if="error" class="form-error block">{{ error }}</p>
    <p v-if="notice" class="form-notice block">{{ notice }}</p>

    <div class="table-wrap">
      <table class="data-table">
        <thead>
          <tr>
            <th>名称</th>
            <th>API Key ID</th>
            <th>API Key</th>
            <th>创建时间</th>
            <th>上次使用时间</th>
            <th>所属人</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-if="loading">
            <td colspan="7" class="empty-cell">加载中…</td>
          </tr>
          <tr v-else-if="!keys.length">
            <td colspan="7" class="empty-cell">还没有 API Key，点击右上角“新建 API Key”创建一个。</td>
          </tr>
          <tr v-for="item in keys" v-else :key="item.id">
            <td class="strong-cell">{{ item.name }}</td>
            <td><code>{{ item.id }}</code></td>
            <td><code>{{ item.key }}</code></td>
            <td>{{ formatDateTime(item.created_at) }}</td>
            <td>{{ item.last_used_at ? formatDateTime(item.last_used_at) : '未使用' }}</td>
            <td>{{ item.owner }}</td>
            <td>
              <button class="link-danger" type="button" @click="removeKey(item)">删除</button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <!-- 新建弹窗 -->
    <div v-if="showCreate" class="modal-mask" @click.self="showCreate = false">
      <div class="modal">
        <h4>新建 API Key</h4>
        <p class="muted">给这个 Key 起个容易辨认的名字，例如“客服机器人”“测试环境”。</p>
        <form @submit.prevent="submitCreate">
          <label class="field">
            <span>名称</span>
            <input
              v-model="newName"
              type="text"
              maxlength="50"
              placeholder="例如：客服机器人"
              :disabled="creating"
              autofocus
            />
          </label>
          <p v-if="createError" class="form-error">{{ createError }}</p>
          <div class="modal-actions">
            <button class="ghost-btn" type="button" :disabled="creating" @click="showCreate = false">取消</button>
            <button class="primary-btn" type="submit" :disabled="creating">
              {{ creating ? '创建中…' : '确认创建' }}
            </button>
          </div>
        </form>
      </div>
    </div>

    <!-- 创建成功展示完整 Key -->
    <div v-if="createdKey" class="modal-mask">
      <div class="modal">
        <h4>API Key 创建成功</h4>
        <p class="muted">
          {{ createdItem ? `名称：${createdItem.name}（${createdItem.id}）` : '' }}
        </p>
        <div class="key-box">
          <code>{{ createdKey }}</code>
        </div>
        <p class="warning-text">请立即复制并妥善保存，关闭后将无法再次查看完整密钥。</p>
        <div class="modal-actions">
          <button class="ghost-btn" type="button" @click="copyCreatedKey">
            {{ copied ? '已复制 ✓' : '复制密钥' }}
          </button>
          <button class="primary-btn" type="button" @click="closeCreatedModal">我已保存</button>
        </div>
      </div>
    </div>
  </section>
</template>
