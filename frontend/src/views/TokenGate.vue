<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { API_BASE } from '../api/client'

const token = ref('')
const saved = ref(false)

onMounted(() => {
  token.value = localStorage.getItem('aiops_token') || ''
  saved.value = !!token.value
})

function save() {
  const v = token.value.trim()
  if (v) localStorage.setItem('aiops_token', v)
  else localStorage.removeItem('aiops_token')
  saved.value = !!v
  window.location.reload()
}

function clear() {
  localStorage.removeItem('aiops_token')
  token.value = ''
  saved.value = false
  window.location.reload()
}
</script>

<template>
  <div class="gate">
    <div class="box card">
      <div class="logo">◈</div>
      <h1>AIOps 控制台</h1>
      <p class="dim">
        请输入访问令牌（对应后端 <code class="mono">AIOPS_API_TOKEN</code>）。
        令牌只保存在本机浏览器 localStorage。
      </p>

      <input
        v-model="token"
        type="password"
        placeholder="粘贴 AIOPS_API_TOKEN"
        @keydown.enter="save"
      />

      <div class="row">
        <button class="primary" @click="save">保存并进入</button>
        <button v-if="saved" class="ghost" @click="clear">清除</button>
      </div>

      <p class="faint tip">
        API 基地址：<code class="mono">{{ API_BASE }}</code>
      </p>
    </div>
  </div>
</template>

<style scoped>
.gate {
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px;
}

.box {
  width: 100%;
  max-width: 420px;
  padding: 30px 28px;
  display: flex;
  flex-direction: column;
  gap: 13px;
  text-align: center;
}

.logo {
  font-size: 30px;
  color: var(--accent);
  line-height: 1;
}

h1 {
  font-size: 18px;
  font-weight: 650;
  margin: 0;
}

p {
  margin: 0;
  font-size: 13px;
  line-height: 1.65;
  text-align: left;
}

.row {
  display: flex;
  gap: 9px;
}

.row button {
  flex: 1;
}

.tip {
  font-size: 11.5px;
  text-align: center;
  margin-top: 4px;
}
</style>
