<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import {
  apiGet,
  fmtDuration,
  fmtTime,
  severityClass,
  statusClass,
  statusLabel,
  type IncidentPage,
  type SelfMetrics,
} from '../api/client'

const page = ref<IncidentPage>({ total: 0, items: [] })
const metrics = ref<SelfMetrics | null>(null)
const loading = ref(true)
const error = ref('')
const statusFilter = ref('')

async function load() {
  loading.value = true
  error.value = ''
  try {
    const qs = statusFilter.value ? `?status=${statusFilter.value}&limit=100` : '?limit=100'
    const [p, m] = await Promise.all([
      apiGet<IncidentPage>(`/api/v1/incidents${qs}`),
      apiGet<SelfMetrics>('/api/v1/self-metrics'),
    ])
    page.value = p
    metrics.value = m
  } catch (e: any) {
    error.value = e?.message || '加载失败'
  } finally {
    loading.value = false
  }
}

onMounted(load)
</script>

<template>
  <div class="wrap">
    <div class="stats">
      <div class="stat card">
        <div class="stat-label">24h 工单</div>
        <div class="stat-value">{{ metrics?.incidents_24h ?? '—' }}</div>
      </div>
      <div class="stat card">
        <div class="stat-label">待审批</div>
        <div class="stat-value" :class="{ warn: (metrics?.pending_approval ?? 0) > 0 }">
          {{ metrics?.pending_approval ?? '—' }}
        </div>
      </div>
      <div class="stat card">
        <div class="stat-label">24h 自动自愈</div>
        <div class="stat-value ok">{{ metrics?.auto_remediated_24h ?? '—' }}</div>
      </div>
      <div class="stat card">
        <div class="stat-label">24h 回滚</div>
        <div class="stat-value" :class="{ bad: (metrics?.rollback_24h ?? 0) > 0 }">
          {{ metrics?.rollback_24h ?? '—' }}
        </div>
      </div>
      <div class="stat card">
        <div class="stat-label">平均 MTTR</div>
        <div class="stat-value">
          {{ metrics?.avg_mttr_seconds != null ? fmtDuration(Math.round(metrics.avg_mttr_seconds)) : '—' }}
        </div>
      </div>
      <div class="stat card">
        <div class="stat-label">24h 工具调用</div>
        <div class="stat-value">{{ metrics?.tool_calls_24h ?? '—' }}</div>
      </div>
    </div>

    <div class="toolbar">
      <h2>排障工单</h2>
      <select v-model="statusFilter" class="filter" @change="load">
        <option value="">全部状态</option>
        <option value="running">排障中</option>
        <option value="pending_approval">待审批</option>
        <option value="resolved">已解决</option>
        <option value="rolled_back">已回滚</option>
        <option value="failed">失败</option>
      </select>
      <button class="ghost" :disabled="loading" @click="load">
        {{ loading ? '刷新中' : '刷新' }}
      </button>
      <span class="dim total">共 {{ page.total }} 条</span>
    </div>

    <div v-if="error" class="err card">{{ error }}</div>

    <div v-else-if="loading" class="empty card">加载中…</div>

    <div v-else-if="page.items.length === 0" class="empty card">
      <div>暂无工单</div>
      <div class="faint">收到 Alertmanager 告警或发起对话排障后会出现</div>
    </div>

    <div v-else class="list">
      <RouterLink
        v-for="it in page.items"
        :key="it.id"
        :to="`/incidents/${it.id}`"
        class="row card"
      >
        <div class="row-main">
          <div class="row-head">
            <span class="badge" :class="severityClass(it.severity)">{{ it.severity }}</span>
            <span class="badge" :class="statusClass(it.status)">{{ statusLabel(it.status) }}</span>
            <span v-if="it.risk_level" class="badge neutral">{{ it.risk_level }}</span>
            <span class="title">{{ it.title }}</span>
          </div>
          <div class="row-meta faint mono">
            {{ it.id }} · {{ it.intent || '未分类' }} · {{ fmtTime(it.created_at) }}
          </div>
        </div>
        <div class="row-side mono">{{ fmtDuration(it.duration_sec) }}</div>
      </RouterLink>
    </div>
  </div>
</template>

<style scoped>
.wrap {
  display: flex;
  flex-direction: column;
  gap: 16px;
  max-width: 1180px;
  margin: 0 auto;
}

.stats {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(155px, 1fr));
  gap: 10px;
}

.stat {
  padding: 13px 15px;
}

.stat-label {
  font-size: 11.5px;
  color: var(--text-faint);
  letter-spacing: 0.02em;
}

.stat-value {
  font-size: 21px;
  font-weight: 650;
  margin-top: 3px;
  font-variant-numeric: tabular-nums;
}

.stat-value.warn {
  color: var(--warning);
}
.stat-value.ok {
  color: var(--ok);
}
.stat-value.bad {
  color: var(--critical);
}

.toolbar {
  display: flex;
  align-items: center;
  gap: 12px;
}

.toolbar h2 {
  font-size: 15px;
  font-weight: 650;
  margin: 0;
}

.filter {
  background: var(--bg-elev-2);
  border: 1px solid var(--border);
  color: var(--text);
  border-radius: var(--radius-sm);
  padding: 5px 9px;
  font-size: 13px;
}

.total {
  margin-left: auto;
  font-size: 12.5px;
}

.err {
  padding: 14px 16px;
  color: #ff8b8e;
  border-color: rgba(229, 72, 77, 0.35);
}

.list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.row {
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 13px 16px;
  color: inherit;
  transition: border-color 0.15s, background 0.15s;
}

.row:hover {
  background: var(--bg-elev-2);
  border-color: var(--border-strong);
}

.row-main {
  flex: 1;
  min-width: 0;
}

.row-head {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-wrap: wrap;
}

.title {
  font-weight: 550;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 62ch;
}

.row-meta {
  font-size: 11.5px;
  margin-top: 4px;
}

.row-side {
  font-size: 12.5px;
  color: var(--text-dim);
  flex-shrink: 0;
}
</style>
