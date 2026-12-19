<script setup>
import { ref } from 'vue'
import { api } from '../api.js'

const emit = defineEmits(['authenticated'])

const mode = ref('login')
const username = ref('')
const password = ref('')
const confirmPassword = ref('')
const error = ref('')
const submitting = ref(false)

function switchMode(next) {
  mode.value = next
  error.value = ''
  password.value = ''
  confirmPassword.value = ''
}

async function handleSubmit() {
  error.value = ''
  const name = username.value.trim()
  if (!name) {
    error.value = '请输入用户名'
    return
  }
  if (!password.value) {
    error.value = '请输入密码'
    return
  }
  if (mode.value === 'register' && password.value !== confirmPassword.value) {
    error.value = '两次输入的密码不一致'
    return
  }

  submitting.value = true
  try {
    const data =
      mode.value === 'register'
        ? await api.register(name, password.value)
        : await api.login(name, password.value)
    emit('authenticated', data.user)
  } catch (err) {
    error.value = err.message || '操作失败，请稍后重试'
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <div class="auth-page">
    <div class="auth-card">
      <div class="auth-brand">
        <span class="brand-logo">AI</span>
        <div>
          <h1>AI 模型助手</h1>
          <p>免费模型聚合 · 自动切换 · 用量统计</p>
        </div>
      </div>

      <div class="auth-tabs">
        <button
          type="button"
          :class="['auth-tab', { active: mode === 'login' }]"
          @click="switchMode('login')"
        >
          登录
        </button>
        <button
          type="button"
          :class="['auth-tab', { active: mode === 'register' }]"
          @click="switchMode('register')"
        >
          注册
        </button>
      </div>

      <form class="auth-form" @submit.prevent="handleSubmit">
        <label class="field">
          <span>用户名</span>
          <input
            v-model="username"
            type="text"
            autocomplete="username"
            placeholder="3-32 位字母、数字、下划线或中文"
            :disabled="submitting"
          />
        </label>

        <label class="field">
          <span>密码</span>
          <input
            v-model="password"
            type="password"
            :autocomplete="mode === 'login' ? 'current-password' : 'new-password'"
            placeholder="至少 6 位"
            :disabled="submitting"
          />
        </label>

        <label v-if="mode === 'register'" class="field">
          <span>确认密码</span>
          <input
            v-model="confirmPassword"
            type="password"
            autocomplete="new-password"
            placeholder="再次输入密码"
            :disabled="submitting"
          />
        </label>

        <p v-if="error" class="form-error">{{ error }}</p>

        <button class="primary-btn block" type="submit" :disabled="submitting">
          {{ submitting ? '请稍候…' : mode === 'login' ? '登录' : '注册并登录' }}
        </button>
      </form>

      <p class="auth-hint">
        {{ mode === 'register' ? '每个账户都是独立空间，API Key、厂商配置、模型渠道与用量统计仅自己可见可用。' : '还没有账号？点击上方“注册”创建一个。' }}
      </p>
    </div>
  </div>
</template>
