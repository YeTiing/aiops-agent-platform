<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { apiGet, apiPost, fmtTime, severityClass, type PendingItem } from '../api/client'

const items = ref<PendingItem[]>([])
const loading = ref(true)
const error = ref('')
const busy = ref('')
const toast = ref('')
let timer: number | undefined

async function load() {
  try {
    const r = await apiGet<{ total: number; items: PendingItem[] }>('/api/v1/approvals/pending')
    items.value = r.items
    error.value = ''
  } catch (e: any) {
    error.value = e?.message || '加载失败'
  } finally {
    loading.value = false
  }
}

async function decide(id: string, decision: 'approve' | 'reject') {
  const verb = decision === 'approve' ? '批准' : '拒绝'
  if (decision === 'approve' && !confirm(`确认${verb}该高危变更并立即执行？`)) return
  busy.value = `${id}:${decision}`
  toast.value = ''
  try {
    await apiPost(`/api/v1/approvals/${id}`, {
      decision,
      comment: `控制台${verb}`,
    })
    toast.value = `${id} 已${verb}`
    await load()
  } catch (e: any) {
    toast.value = `${id} ${verb}失败：${e?.message || e}`
  } finally {
    busy.value = ''
  }
}

onMounted(() => {
  load()
  // 审批是时效性操作（15 分钟超时），轮询保持列表新鲜
  timer = window.setInterval(load, 15000)
})

onUnmounted(() => {
  if (timer) window.clearInterval(timer)
})
</script>

<template>
  <div class="wrap">
    <div class="head">
      <h2>待审批高危变更</h2>
      <span class="dim mono">{{ items.length }} 条</span>
      <button class="ghost" :disabled="loading" @click="load">刷新</button>
    </div>

    <div class="hint card">
      <strong>L2 审批规则</strong>：高风险动作（重启容器、恢复渠道、禁最后渠道、改配置）
      必须人工批准；15 分钟未处理自动拒绝，工单保留排障报告。
    </div>

    <div v-if="toast" class="toast card">{{ toast }}</div>
    <div v-if="error" class="err card">{{ error }}</div>
    <div v-else-if="loading" class="empty card">加载中…</div>

    <div v-else-if="items.length === 0" class="empty card">
      <div>当前没有待审批项</div>
      <div class="faint">策略引擎判定为 L2 的变更会出现在这里</div>
    </div>

    <div v-else class="list">
      <div v-for="it in items" :key="it.incident_id" class="item card">
        <div class="item-top">
          <span class="badge" :class="severityClass(it.severity)">{{ it.severity }}</span>
          <span class="badge critical">{{ it.risk_level || 'L2' }}</span>
          <RouterLink :to="`/incidents/${it.incident_id}`" class="item-title">
            {{ it.title }}
          </RouterLink>
        </div>

        <div class="item-meta faint mono">
          {{ it.incident_id }} · {{ fmtTime(it.created_at) }}
        </div>

        <div class="item-body">
          <div class="field">
            <div class="f-k">根因</div>
            <div class="f-v">{{ it.root_cause || '（未给出）' }}</div>
          </div>
          <template v-if="it.plan?.action">
            <div class="field">
              <div class="f-k">将执行</div>
              <div class="f-v mono">{{ it.plan.action.tool }}</div>
            </div>
            <div class="field">
              <div class="f-k">参数</div>
              <div class="f-v"><pre>{{ JSON.stringify(it.plan.action.args, null, 2) }}</pre></div>
            </div>
            <div class="field">
              <div class="f-k">影响面</div>
              <div class="f-v">{{ it.plan.action.impact || '—' }}</div>
            </div>
          </template>
        </div>

        <div class="item-actions">
          <button
            class="primary"
            :disabled="!!busy"
            @click="decide(it.incident_id, 'approve')"
          >
            {{ busy === `${it.incident_id}:approve` ? '执行中…' : '批准并执行' }}
          </button>
          <button class="danger" :disabled="!!busy" @click="decide(it.incident_id, 'reject')">
            {{ busy === `${it.incident_id}:reject` ? '处理中…' : '拒绝' }}
          </button>
          <RouterLink :to="`/incidents/${it.incident_id}`" class="detail-link">
            查看完整证据链 →
          </RouterLink>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.wrap {
  display: flex;
  flex-direction: column;
  gap: 12px;
  max-width: 980px;
  margin: 0 auto;
}

.head {
  display: flex;
  align-items: center;
  gap: 12px;
}

.head h2 {
  font-size: 16px;
  font-weight: 650;
  margin: 0;
}

.head button {
  margin-left: auto;
}

.hint {
  padding: 12px 16px;
  font-size: 12.5px;
  color: var(--text-dim);
  line-height: 1.7;
}

.hint strong {
  color: var(--warning);
  font-weight: 650;
}

.toast {
  padding: 11px 15px;
  font-size: 13px;
  border-color: var(--border-strong);
}

.err {
  padding: 14px 16px;
  color: #ff8b8e;
  border-color: rgba(229, 72, 77, 0.35);
}

.list {
  display: flex;
  flex-direction: column;
  gap: 11px;
}

.item {
  padding: 16px 18px;
  border-color: rgba(247, 107, 21, 0.28);
}

.item-top {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.item-title {
  font-weight: 600;
  font-size: 14.5px;
  color: var(--text);
}

.item-title:hover {
  color: var(--accent);
}

.item-meta {
  font-size: 11.5px;
  margin-top: 5px;
}

.item-body {
  display: flex;
  flex-direction: column;
  gap: 9px;
  margin: 13px 0;
}

.field {
  display: grid;
  grid-template-columns: 66px 1fr;
  gap: 12px;
  font-size: 13px;
  align-items: start;
}

.f-k {
  color: var(--text-faint);
  font-size: 12.5px;
}

.f-v {
  word-break: break-word;
}

.item-actions {
  display: flex;
  align-items: center;
  gap: 9px;
  flex-wrap: wrap;
  padding-top: 12px;
  border-top: 1px solid var(--border);
}

.detail-link {
  margin-left: auto;
  font-size: 12.5px;
  color: var(--text-dim);
}

.detail-link:hover {
  color: var(--accent);
}
</style>
