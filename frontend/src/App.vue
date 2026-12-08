<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { RouterLink, RouterView, useRoute } from 'vue-router'
import { apiGet, getToken, clearToken } from './api/client'
import TokenGate from './views/TokenGate.vue'

const route = useRoute()

const nav = [
  { to: '/incidents', label: '工单', key: 'incidents' },
  { to: '/approvals', label: '审批', key: 'approvals' },
  { to: '/chat', label: '对话排障', key: 'chat' },
]

const activeKey = computed(() => {
  if (route.path.startsWith('/incidents')) return 'incidents'
  if (route.path.startsWith('/approvals')) return 'approvals'
  if (route.path.startsWith('/chat')) return 'chat'
  return ''
})

// 鉴权门：无 token 或 token 被拒时显示 TokenGate
const authed = ref(false)
const checking = ref(true)

async function check() {
  if (!getToken()) {
    authed.value = false
    checking.value = false
    return
  }
  try {
    await apiGet('/api/v1/self-metrics')
    authed.value = true
  } catch {
    authed.value = false
  } finally {
    checking.value = false
  }
}

function logout() {
  clearToken()
  authed.value = false
}

onMounted(check)
</script>

<template>
  <div v-if="checking" class="boot">
    <span class="spin">◈</span>
  </div>

  <TokenGate v-else-if="!authed" />

  <div v-else class="shell">
    <header class="topbar">
      <div class="brand">
        <span class="logo">◈</span>
        <span class="brand-text">AIOps</span>
        <span class="brand-sub">智能监控排障 · 分级自愈</span>
      </div>

      <nav class="nav">
        <RouterLink
          v-for="item in nav"
          :key="item.key"
          :to="item.to"
          class="nav-link"
          :class="{ active: activeKey === item.key }"
        >
          {{ item.label }}
        </RouterLink>
      </nav>

      <a class="metrics-link mono" href="/metrics" target="_blank" rel="noreferrer">/metrics</a>
      <button class="ghost logout" @click="logout">退出</button>
    </header>

    <main class="content">
      <RouterView />
    </main>
  </div>
</template>

<style scoped>
.boot {
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--accent);
  font-size: 28px;
}

.shell {
  display: flex;
  flex-direction: column;
  height: 100%;
}

.topbar {
  display: flex;
  align-items: center;
  gap: 28px;
  height: 54px;
  padding: 0 22px;
  border-bottom: 1px solid var(--border);
  background: rgba(22, 26, 33, 0.85);
  backdrop-filter: blur(10px);
  flex-shrink: 0;
}

.brand {
  display: flex;
  align-items: baseline;
  gap: 8px;
}

.logo {
  color: var(--accent);
  font-size: 17px;
}

.brand-text {
  font-size: 15px;
  font-weight: 700;
  letter-spacing: 0.03em;
}

.brand-sub {
  font-size: 11.5px;
  color: var(--text-faint);
}

.nav {
  display: flex;
  gap: 2px;
  margin-left: 8px;
}

.nav-link {
  padding: 6px 14px;
  border-radius: var(--radius-sm);
  color: var(--text-dim);
  font-size: 13.5px;
  transition: background 0.15s, color 0.15s;
}

.nav-link:hover {
  background: var(--bg-elev-2);
  color: var(--text);
}

.nav-link.active {
  background: var(--bg-elev-2);
  color: var(--text);
  font-weight: 600;
}

.metrics-link {
  margin-left: auto;
  font-size: 12px;
  color: var(--text-faint);
}

.logout {
  font-size: 12px;
  padding: 4px 10px;
}

.content {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 22px;
}
</style>
