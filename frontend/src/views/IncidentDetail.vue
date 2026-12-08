<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { RouterLink, useRouter } from 'vue-router'
import {
  apiGet,
  apiPost,
  fmtDuration,
  fmtTime,
  severityClass,
  statusClass,
  statusLabel,
  type IncidentDetail,
} from '../api/client'

const props = defineProps<{ id: string }>()
const router = useRouter()

const inc = ref<IncidentDetail | null>(null)
const loading = ref(true)
const error = ref('')
const busy = ref('')
const toast = ref('')

const planAction = computed(() => {
  const plan = inc.value?.remediation_plan
  if (!plan || !plan.need_change) return null
  return plan.action || null
})

const policy = computed(() => planAction.value?.policy || null)

async function load() {
  loading.value = true
  error.value = ''
  try {
    inc.value = await apiGet<IncidentDetail>(`/api/v1/incidents/${props.id}`)
  } catch (e: any) {
    error.value = e?.message || '加载失败'
  } finally {
    loading.value = false
  }
}

async function approve(decision: 'approve' | 'reject') {
  busy.value = decision
  toast.value = ''
  try {
    await apiPost(`/api/v1/approvals/${props.id}`, {
      decision,
      comment: decision === 'approve' ? '控制台批准' : '控制台拒绝',
    })
    toast.value = decision === 'approve' ? '已批准，执行与复检完成' : '已拒绝'
    await load()
  } catch (e: any) {
    toast.value = `操作失败：${e?.message || e}`
  } finally {
    busy.value = ''
  }
}

async function rollback() {
  if (!confirm('确认按快照回滚该工单的所有变更？')) return
  busy.value = 'rollback'
  toast.value = ''
  try {
    const r = await apiPost<{ rolled_back_actions: number; errors: string[] }>(
      `/api/v1/incidents/${props.id}/rollback`,
    )
    toast.value = r.rolled_back_actions
      ? `已回滚 ${r.rolled_back_actions} 个动作`
      : `没有可回滚的动作${r.errors.length ? '：' + r.errors.join('; ') : ''}`
    await load()
  } catch (e: any) {
    toast.value = `回滚失败：${e?.message || e}`
  } finally {
    busy.value = ''
  }
}

async function exportKb() {
  busy.value = 'export'
  toast.value = ''
  try {
    const r = await apiPost<{ status: string; doc_path: string | null }>(
      `/api/v1/incidents/${props.id}/export-kb`,
    )
    toast.value = `已提交知识库沉淀（${r.status}）`
    setTimeout(load, 1500)
  } catch (e: any) {
    toast.value = `沉淀失败：${e?.message || e}`
  } finally {
    busy.value = ''
  }
}

onMounted(load)
</script>

<template>
  <div class="wrap">
    <div class="crumb">
      <RouterLink to="/incidents" class="back">← 返回工单列表</RouterLink>
    </div>

    <div v-if="error" class="err card">{{ error }}</div>
    <div v-else-if="loading" class="empty card">加载中…</div>

    <template v-else-if="inc">
      <!-- 头部 -->
      <div class="head card">
        <div class="head-top">
          <span class="badge" :class="severityClass(inc.severity)">{{ inc.severity }}</span>
          <span class="badge" :class="statusClass(inc.status)">{{ statusLabel(inc.status) }}</span>
          <span v-if="inc.risk_level" class="badge neutral">{{ inc.risk_level }}</span>
          <span v-if="inc.kb_exported" class="badge ok">已入知识库</span>
        </div>
        <h1>{{ inc.title }}</h1>
        <div class="head-meta faint mono">
          {{ inc.id }} · 来源 {{ inc.source }} · {{ fmtTime(inc.created_at) }} ·
          耗时 {{ fmtDuration(inc.duration_sec) }}
        </div>

        <div v-if="toast" class="toast">{{ toast }}</div>

        <div class="actions">
          <template v-if="inc.status === 'pending_approval'">
            <button class="primary" :disabled="!!busy" @click="approve('approve')">
              {{ busy === 'approve' ? '执行中…' : '批准执行' }}
            </button>
            <button class="danger" :disabled="!!busy" @click="approve('reject')">
              {{ busy === 'reject' ? '处理中…' : '拒绝' }}
            </button>
          </template>
          <button
            v-if="inc.actions.length > 0"
            class="danger"
            :disabled="!!busy"
            @click="rollback"
          >
            {{ busy === 'rollback' ? '回滚中…' : '一键回滚' }}
          </button>
          <button
            v-if="['resolved', 'rolled_back', 'rejected', 'failed'].includes(inc.status)"
            class="ghost"
            :disabled="!!busy || inc.kb_exported"
            @click="exportKb"
          >
            {{ inc.kb_exported ? '已沉淀' : busy === 'export' ? '提交中…' : '沉淀为知识' }}
          </button>
          <button class="ghost" :disabled="loading" @click="load">刷新</button>
        </div>
      </div>

      <!-- 根因 -->
      <section class="card sect">
        <h3>根因结论</h3>
        <p class="root">{{ inc.root_cause || '（未给出）' }}</p>
      </section>

      <!-- 处置计划 + 策略校验 -->
      <section v-if="planAction" class="card sect">
        <h3>处置计划</h3>
        <div class="kv">
          <div class="k">动作</div>
          <div class="v mono">{{ planAction.tool }}</div>
          <div class="k">参数</div>
          <div class="v"><pre>{{ JSON.stringify(planAction.args, null, 2) }}</pre></div>
          <div class="k">影响面</div>
          <div class="v">{{ planAction.impact || '—' }}</div>
          <div class="k">预期结果</div>
          <div class="v">{{ planAction.expected_outcome || '—' }}</div>
        </div>

        <template v-if="policy">
          <h4>策略引擎判定</h4>
          <div class="policy-head">
            <span class="badge" :class="policy.effective_risk === 'L1' ? 'ok' : 'critical'">
              {{ policy.effective_risk }}
            </span>
            <span class="dim">
              声明 {{ policy.declared_risk }} →
              生效 {{ policy.effective_risk }} ·
              {{ policy.requires_approval ? '需人工审批' : '允许自动执行' }}
            </span>
          </div>
          <div class="checks">
            <div
              v-for="c in policy.checks"
              :key="c.name"
              class="check"
              :class="{ pass: c.passed, fail: !c.passed }"
            >
              <span class="ck-icon">{{ c.passed ? '✓' : '✕' }}</span>
              <span class="ck-name mono">{{ c.name }}</span>
              <span class="ck-detail">{{ c.detail }}</span>
            </div>
          </div>
        </template>
      </section>

      <!-- 证据链 -->
      <section class="card sect">
        <h3>证据链 · 工具调用（{{ inc.audits.length }}）</h3>
        <div v-if="inc.audits.length === 0" class="faint">暂无工具调用记录</div>
        <div v-else class="audits">
          <div v-for="a in inc.audits" :key="a.id" class="audit" :class="{ bad: !a.success }">
            <div class="audit-top">
              <span class="badge" :class="a.risk_level === 'L0' ? 'neutral' : 'warning'">
                {{ a.risk_level }}
              </span>
              <span class="audit-tool mono">{{ a.tool_name }}</span>
              <span class="audit-ms faint mono">{{ a.duration_ms }}ms</span>
              <span class="badge" :class="a.success ? 'ok' : 'fatal'">
                {{ a.success ? 'ok' : 'fail' }}
              </span>
            </div>
            <div class="audit-sum">{{ a.result_summary || '—' }}</div>
            <div v-if="a.error" class="audit-err mono">{{ a.error }}</div>
          </div>
        </div>
      </section>

      <!-- 变更与复检 -->
      <section class="card sect">
        <h3>变更与复检（{{ inc.actions.length }}）</h3>
        <div v-if="inc.actions.length === 0" class="faint">未执行变更</div>
        <div v-else class="actions-list">
          <div v-for="a in inc.actions" :key="a.id" class="act">
            <div class="act-top">
              <span class="badge" :class="a.risk_level === 'L1' ? 'info' : 'critical'">
                {{ a.risk_level }}
              </span>
              <span class="mono">{{ a.action_type }}</span>
              <span class="badge" :class="a.approval_status === 'approved' ? 'ok' : 'neutral'">
                {{ a.approval_status }}
              </span>
              <span v-if="a.approver" class="faint">批准人 {{ a.approver }}</span>
              <span v-if="a.rolled_back" class="badge critical">已回滚</span>
            </div>
            <div class="act-meta faint mono">{{ fmtTime(a.executed_at) }}</div>
            <details class="snap">
              <summary>变更前快照</summary>
              <pre>{{ JSON.stringify(a.before_snapshot, null, 2) }}</pre>
            </details>
            <details v-if="a.verify_detail" class="snap">
              <summary>复检详情</summary>
              <pre>{{ JSON.stringify(a.verify_detail, null, 2) }}</pre>
            </details>
          </div>
        </div>
      </section>

      <!-- 报告 -->
      <section class="card sect">
        <h3>排障报告</h3>
        <pre class="report">{{ inc.report_md || '（尚未生成）' }}</pre>
      </section>

      <!-- 原始告警 -->
      <section class="card sect">
        <details>
          <summary class="dim">原始告警载荷</summary>
          <pre>{{ JSON.stringify(inc.alert_payload, null, 2) }}</pre>
        </details>
      </section>
    </template>
  </div>
</template>

<style scoped>
.wrap {
  display: flex;
  flex-direction: column;
  gap: 12px;
  max-width: 1080px;
  margin: 0 auto;
}

.crumb {
  font-size: 13px;
}

.back {
  color: var(--text-dim);
}

.back:hover {
  color: var(--text);
}

.err {
  padding: 14px 16px;
  color: #ff8b8e;
  border-color: rgba(229, 72, 77, 0.35);
}

.head {
  padding: 18px 20px;
}

.head-top {
  display: flex;
  gap: 7px;
  flex-wrap: wrap;
}

.head h1 {
  font-size: 19px;
  font-weight: 650;
  margin: 9px 0 5px;
  line-height: 1.45;
}

.head-meta {
  font-size: 11.5px;
}

.toast {
  margin-top: 12px;
  padding: 9px 13px;
  border-radius: var(--radius-sm);
  background: var(--bg-elev-2);
  border: 1px solid var(--border-strong);
  font-size: 13px;
}

.actions {
  display: flex;
  gap: 8px;
  margin-top: 15px;
  flex-wrap: wrap;
}

.sect {
  padding: 16px 20px;
}

.sect h3 {
  font-size: 13.5px;
  font-weight: 650;
  margin: 0 0 12px;
  color: var(--text-dim);
  letter-spacing: 0.02em;
}

.sect h4 {
  font-size: 12.5px;
  font-weight: 650;
  margin: 18px 0 9px;
  color: var(--text-dim);
}

.root {
  margin: 0;
  font-size: 14.5px;
  line-height: 1.7;
}

.kv {
  display: grid;
  grid-template-columns: 76px 1fr;
  gap: 9px 14px;
  font-size: 13px;
}

.kv .k {
  color: var(--text-faint);
  font-size: 12.5px;
}

.policy-head {
  display: flex;
  align-items: center;
  gap: 9px;
  font-size: 12.5px;
}

.checks {
  display: flex;
  flex-direction: column;
  gap: 5px;
  margin-top: 10px;
}

.check {
  display: flex;
  align-items: baseline;
  gap: 9px;
  font-size: 12.5px;
  padding: 7px 11px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
  background: var(--bg);
}

.check.pass {
  border-color: rgba(48, 164, 108, 0.28);
}

.check.fail {
  border-color: rgba(229, 72, 77, 0.32);
  background: rgba(229, 72, 77, 0.05);
}

.ck-icon {
  font-weight: 700;
}

.check.pass .ck-icon {
  color: var(--ok);
}

.check.fail .ck-icon {
  color: var(--fatal);
}

.ck-name {
  color: var(--text);
  flex-shrink: 0;
}

.ck-detail {
  color: var(--text-faint);
}

.audits,
.actions-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.audit,
.act {
  padding: 10px 13px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
  background: var(--bg);
}

.audit.bad {
  border-color: rgba(229, 72, 77, 0.3);
}

.audit-top,
.act-top {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  font-size: 12.5px;
}

.audit-tool {
  font-weight: 600;
}

.audit-ms {
  margin-left: auto;
  font-size: 11.5px;
}

.audit-sum {
  font-size: 12.5px;
  color: var(--text-dim);
  margin-top: 5px;
  word-break: break-word;
}

.audit-err {
  font-size: 11.5px;
  color: #ff8b8e;
  margin-top: 4px;
}

.act-meta {
  font-size: 11.5px;
  margin-top: 4px;
}

.snap {
  margin-top: 8px;
}

.snap summary {
  cursor: pointer;
  font-size: 12px;
  color: var(--text-faint);
}

.snap summary:hover {
  color: var(--text-dim);
}

.snap pre {
  margin-top: 7px;
}

.report {
  font-family: var(--mono);
  font-size: 12.5px;
  line-height: 1.75;
}

details summary {
  cursor: pointer;
  font-size: 12.5px;
}

details pre {
  margin-top: 9px;
}
</style>
