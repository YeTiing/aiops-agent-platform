<script setup lang="ts">
import { nextTick, ref } from 'vue'
import { apiUrl, getToken, severityClass } from '../api/client'

interface EventItem {
  event: string
  incident_id: string
  data: Record<string, any>
  ts: string
}

const messages = ref<{ role: 'user' | 'assistant'; text: string }[]>([])
const events = ref<EventItem[]>([])
const input = ref('')
const streaming = ref(false)
const error = ref('')
const scroller = ref<HTMLElement | null>(null)

const EVENT_LABEL: Record<string, string> = {
  start: '开始',
  route: '意图路由',
  thinking: '推理',
  tool_call: '调用工具',
  tool_result: '工具结果',
  evidence: '证据',
  plan: '处置计划',
  approval_required: '待审批',
  verify: '复检',
  report: '报告',
  error: '错误',
  done: '完成',
}

function evClass(ev: string): string {
  if (ev === 'error') return 'fatal'
  if (ev === 'approval_required') return 'warning'
  if (ev === 'report' || ev === 'done') return 'ok'
  if (ev === 'evidence') return 'info'
  return 'neutral'
}

async function scrollDown() {
  await nextTick()
  if (scroller.value) scroller.value.scrollTop = scroller.value.scrollHeight
}

function summarize(ev: EventItem): string {
  const d = ev.data || {}
  switch (ev.event) {
    case 'route':
      return `intent = ${d.intent}`
    case 'thinking':
      return d.root_cause || JSON.stringify(d).slice(0, 200)
    case 'evidence':
      return `[E${d.index}] ${d.source}: ${d.summary}`
    case 'plan':
      return d.need_change
        ? `需变更：${d.action?.tool}（${d.action?.risk_level || '待定'}）`
        : '无需变更，直接出报告'
    case 'approval_required':
      return '已挂起，等待人工审批（到「审批」页处理）'
    case 'verify':
      return `passed=${d.verify_result?.passed} rolled_back=${d.verify_result?.rolled_back}`
    case 'report':
      return (d.report_md || '').slice(0, 300)
    default:
      return JSON.stringify(d).slice(0, 200)
  }
}

async function send() {
  const text = input.value.trim()
  if (!text || streaming.value) return

  messages.value.push({ role: 'user', text })
  input.value = ''
  events.value = []
  streaming.value = true
  error.value = ''
  await scrollDown()

  try {
    const resp = await fetch(apiUrl('/api/v1/chat/stream'), {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${getToken()}`,
      },
      body: JSON.stringify({ message: text }),
    })

    if (!resp.ok || !resp.body) {
      let detail = `${resp.status}`
      try {
        const b = await resp.json()
        detail = b?.detail || detail
      } catch {
        /* 忽略 */
      }
      throw new Error(detail)
    }

    const reader = resp.body.getReader()
    const decoder = new TextDecoder()
    let buffer = ''
    let reportText = ''

    while (true) {
      const { done, value } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })

      // SSE：事件以空行分隔
      const chunks = buffer.split('\n\n')
      buffer = chunks.pop() || ''

      for (const chunk of chunks) {
        const lines = chunk.split('\n')
        let eventName = 'message'
        let dataLine = ''
        for (const line of lines) {
          if (line.startsWith('event:')) eventName = line.slice(6).trim()
          else if (line.startsWith('data:')) dataLine += line.slice(5).trim()
        }
        if (!dataLine) continue
        try {
          const parsed = JSON.parse(dataLine)
          const ev: EventItem = {
            event: parsed.event || eventName,
            incident_id: parsed.incident_id,
            data: parsed.data || {},
            ts: parsed.ts,
          }
          events.value.push(ev)
          if (ev.event === 'report' && ev.data.report_md) {
            reportText = ev.data.report_md
          }
          await scrollDown()
        } catch {
          /* 忽略无法解析的行 */
        }
      }
    }

    messages.value.push({
      role: 'assistant',
      text: reportText || '（本次没有产生报告，请查看右侧事件流）',
    })
  } catch (e: any) {
    error.value = e?.message || '请求失败'
    messages.value.push({ role: 'assistant', text: `请求失败：${error.value}` })
  } finally {
    streaming.value = false
    await scrollDown()
  }
}

function onKey(e: KeyboardEvent) {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault()
    send()
  }
}
</script>

<template>
  <div class="wrap">
    <div class="head">
      <h2>对话排障</h2>
      <span class="faint">知识问答走 RAG 检索并强制标注出处；现场问题自动取证</span>
    </div>

    <div class="stage">
      <!-- 左：对话 -->
      <div class="chat card">
        <div ref="scroller" class="chat-body">
          <div v-if="messages.length === 0" class="empty">
            <div>描述你遇到的问题</div>
            <div class="faint">
              例如「502 和 504 有什么区别」或「帮我排查渠道被自动禁用」
            </div>
          </div>
          <div
            v-for="(m, i) in messages"
            :key="i"
            class="msg"
            :class="m.role"
          >
            <div class="msg-role faint">{{ m.role === 'user' ? '我' : 'AIOps' }}</div>
            <div class="msg-text">{{ m.text }}</div>
          </div>
          <div v-if="streaming" class="msg assistant">
            <div class="msg-role faint">AIOps</div>
            <div class="msg-text typing">正在取证…</div>
          </div>
        </div>

        <div class="chat-input">
          <textarea
            v-model="input"
            rows="2"
            placeholder="Enter 发送，Shift+Enter 换行"
            :disabled="streaming"
            @keydown="onKey"
          />
          <button class="primary" :disabled="streaming || !input.trim()" @click="send">
            {{ streaming ? '处理中' : '发送' }}
          </button>
        </div>
      </div>

      <!-- 右：实时事件流 -->
      <div class="trace card">
        <div class="trace-head">
          <span>排障轨迹</span>
          <span class="faint mono">{{ events.length }} 事件</span>
        </div>
        <div class="trace-body">
          <div v-if="events.length === 0" class="faint trace-empty">等待请求…</div>
          <div v-for="(ev, i) in events" :key="i" class="trace-item">
            <span class="badge" :class="evClass(ev.event)">{{ EVENT_LABEL[ev.event] || ev.event }}</span>
            <span class="trace-text">{{ summarize(ev) }}</span>
          </div>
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
  height: 100%;
  max-width: 1320px;
  margin: 0 auto;
}

.head {
  display: flex;
  align-items: baseline;
  gap: 12px;
  flex-shrink: 0;
}

.head h2 {
  font-size: 16px;
  font-weight: 650;
  margin: 0;
}

.head .faint {
  font-size: 12.5px;
}

.stage {
  display: grid;
  grid-template-columns: 1.35fr 1fr;
  gap: 12px;
  flex: 1;
  min-height: 0;
}

.chat {
  display: flex;
  flex-direction: column;
  min-height: 0;
}

.chat-body {
  flex: 1;
  overflow-y: auto;
  padding: 16px;
  display: flex;
  flex-direction: column;
  gap: 15px;
}

.msg {
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.msg-role {
  font-size: 11px;
  letter-spacing: 0.04em;
  text-transform: uppercase;
}

.msg-text {
  font-size: 13.5px;
  line-height: 1.72;
  white-space: pre-wrap;
  word-break: break-word;
  padding: 10px 14px;
  border-radius: var(--radius-sm);
  background: var(--bg-elev-2);
  border: 1px solid var(--border);
}

.msg.user .msg-text {
  background: rgba(74, 158, 255, 0.09);
  border-color: rgba(74, 158, 255, 0.26);
}

.typing {
  color: var(--text-dim);
  animation: pulse 1.4s ease-in-out infinite;
}

.chat-input {
  display: flex;
  gap: 9px;
  padding: 12px;
  border-top: 1px solid var(--border);
  align-items: flex-end;
}

.chat-input textarea {
  resize: none;
}

.chat-input button {
  height: 38px;
  flex-shrink: 0;
}

.trace {
  display: flex;
  flex-direction: column;
  min-height: 0;
}

.trace-head {
  display: flex;
  justify-content: space-between;
  padding: 12px 15px;
  border-bottom: 1px solid var(--border);
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-dim);
  flex-shrink: 0;
}

.trace-body {
  flex: 1;
  overflow-y: auto;
  padding: 11px;
  display: flex;
  flex-direction: column;
  gap: 7px;
}

.trace-empty {
  padding: 20px 8px;
  font-size: 12.5px;
}

.trace-item {
  display: flex;
  gap: 8px;
  align-items: flex-start;
  font-size: 12px;
  padding: 7px 9px;
  border-radius: var(--radius-sm);
  background: var(--bg);
  border: 1px solid var(--border);
}

.trace-text {
  color: var(--text-dim);
  word-break: break-word;
  flex: 1;
  line-height: 1.55;
}

@media (max-width: 1000px) {
  .stage {
    grid-template-columns: 1fr;
  }
}
</style>
